# Silent mail loss: findings and proposed fixes

Date: 27 December 2026 (NZDT). Status: **proposal**. The router part
(step 1 of the order of work) is built. The Gmail parts of steps 2 to 4, and the
SES alarms, are **built on branch, not deployed**. The JMAP and bouncer parts, the
SNS redrive policy and step 5 are not built. The findings and line numbers
describe the code before these fixes.

Paths are under `terraform/modules/ses-mail/` unless they start with `docs/`.
"Confirmed" means read in the code and reproduced by a test, or checked against
the live settings. "Inferred" is marked. Live mail counts are deliberately not
recorded here.

## Summary

Mail can be lost silently, and one path does so in normal use: **an address
written with capital letters does not match its routing rule**. The email is
kept in S3, delivered nowhere, counted as a success and expired after 90 days.

Failing tests are in `tests/`:

```bash
python3 -m venv .venv-tests
.venv-tests/bin/pip install -r terraform/modules/ses-mail/tests/requirements.txt
.venv-tests/bin/python -m pytest -q terraform/modules/ses-mail/tests
```

## The five original leads

| Lead | Verdict |
| --- | --- |
| 1. Router reports success when a record fails | **Confirmed.** `lambda/router_enrichment.py:316-318` catches it; `:390` returns 200. A metric alarm does fire if monitoring is on. |
| 2. Router ignores `FailedEntryCount` | **Partly.** It is read (`:338-348`), but only logged and counted. The invocation still succeeds. |
| 3. Unknown action is swallowed | **Confirmed.** `KeyError` at `:297`, caught at `:316`. Every action for that email is lost. |
| 4. EventBridge retry, dead-letter queue and alarm | **Worse than thought.** It stops after 2 retries *or* 1 hour. The dead-letter queues are set but have no policy letting EventBridge write to them, and nothing alarms on the drop. |
| 5. `receiptHandle` used for batch failures | **Confirmed in two handlers:** `lambda/gmail_forwarder.py:210,251` and `lambda/jmap_deliverer.py:489`. Harmless at batch size 1. With larger batches Lambda would retry the whole batch, so the harm is duplicates rather than loss. |

## What happens at each step

| Step | Error | Timeout | Throttle | Partial batch |
| --- | --- | --- | --- | --- |
| SES receipt rule: S3 write, then SNS notice (`ses.tf:51-56,75-80`) | SES retries, then gives up (`PublishExpired`). No alarm. | Same | Same | One email at a time |
| SNS to router (`lambda.tf:245-254`) | Service faults retried for up to 23 days. A deleted function or permission is dropped at once: no redrive policy. | Same | Same | One record per message |
| Router lookup (`lambda/router_enrichment.py:732-816`) | Treated as "no rule" and cached | SDK error, same result | Same | n/a |
| Router record (`:276-318`) | Swallowed, 200 returned | Lambda retries twice over about 3 minutes, then discards | Retried for up to 6 hours, then discarded with no alarm | Failed records dropped |
| Router publish (`:338-390`) | A failed call raises. A failed entry is swallowed. | Raises | Either of these | Failed entries dropped |
| Event bus to queue (`eventbridge.tf:192-201,240-249`, `jmap.tf:157-166`) | Permission faults go straight to an unwritable dead-letter queue | 2 retries or 1 hour, then lost | Same | One target per rule |
| Queue to Gmail or JMAP handler | 3 attempts, then dead-letter queue with alarm | Same, but the visibility timeout equals the function timeout, so duplicates are possible | Message returns to the queue, and can use up attempts | Batch size 1 |
| Queue to bouncer | 3 attempts, then dead-letter queue with alarm | Same | Same | Correct (`messageId`) |
| Gmail expired token | Moved to retry queue, run by hand | n/a | n/a | n/a |
| Retry processor (`stepfunctions/retry-processor.yaml:53-86`) | A reported delivery failure is ignored and the message **deleted** | Goes to a broken failure branch | Same | Result not checked |
| Dead-letter queues | Deleted after 14 days | n/a | n/a | n/a |

## Where mail can stop, ranked by likelihood and harm

### 1. Capital letters in the address (happens in normal use)

`lambda/router_enrichment.py:655-683`, then `:598-600`.

1. An email arrives for `User@Example.com`; the rule is `user@example.com` or `*@example.com`.
2. SES matches the domain without regard to case, and keeps the case it was sent.
3. The DynamoDB key is case-sensitive, so neither rule matches.
4. The action becomes `store`: one log warning, a success metric, no handler.
5. The raw email expires after 90 days.

**Fix:** lower-case the address for lookup, and lower-case rule keys when saved.
Existing rules with capitals must be corrected first.

### 2. No rule matches at all

`lambda/router_enrichment.py:598-600`. Same outcome as above. The "no rule"
answer is also cached for the life of the container (`:732`), so a new rule may
not apply at once.

**Fix:** a `NoRuleMatched` metric with an alarm, and no caching of misses.

### 3. A failed or malformed rule lookup looks like "no rule"

`lambda/router_enrichment.py:797-816`.

1. DynamoDB throttles or errors, or the rule holds bad `metadata` JSON (`:792`).
2. The function returns `None`, which is cached.
3. A wider wildcard rule is used (which could bounce the email), or `store`.
4. It is counted as a success. There is no retry, dead-letter entry or alarm.

**Fix:** raise. Cache nothing, or only valid rules for a short time.

### 4. Dead letters expire after 14 days

`handler-queues.tf:10`, `jmap.tf`.

1. A handler fails three times and the message reaches its dead-letter queue.
2. The alarm fires once. It does not fire again while it is still in alarm, even
   if more emails arrive.
3. After 14 days from the original send, SQS deletes the message.

This is not silent at first, but the final loss is.
**Fix:** alarm again when the oldest message passes 7 days, and let the
reconciliation check report undelivered mail daily. The redrive runbook
(`ssm_runbooks.tf:121`) also leaves out the JMAP and retry dead-letter queues.

### 5. The retry processor deletes undelivered mail

`stepfunctions/retry-processor.yaml:53-86`.

1. The Gmail token expires and mail waits in the retry queue.
2. The processor calls the Gmail Lambda, which returns 200 with `batchItemFailures`.
3. The state machine does not look, and deletes the message.

**Fix:** a `Choice` state that keeps the message when `batchItemFailures` is not empty.

### 6. The router swallows failures (leads 1 to 3)

**Fix:** raise if any record or entry fails, and on unknown or empty actions.

### 7. The router has no dead-letter queue

`lambda.tf:47-79`. After about 3 minutes of retries the event is discarded.
**Fix:** a failure destination with a depth alarm. This must ship with fix 6.

### 8. EventBridge cannot write to its dead-letter queues

Queue policies exist only for the main queues (`eventbridge.tf:257-320`, `jmap.tf:170-203`).
The live queues have none either. **Fix:** a policy on each dead-letter queue,
default retries (185 attempts, 24 hours), and an alarm on
`InvocationsFailedToBeSentToDlq` and `FailedInvocations`.

### 9. Actions nobody handles

`deliver-to-jmap` when JMAP is not deployed (`jmap.tf:121`), or a rule with an
empty `actions` list. Both count as success. **Fix:** reject both when run and when saved.

### 10. Other retry processor faults

- The failure branch (`:93-113`) uses `$.MessageId`, but the fields were renamed
  in lower case (`:44-50`), so it crashes. Correcting only the names would make
  it delete the message, because that branch ends in a delete.
- `Messages[10]` (`:124`) never exists, so each run handles one batch of 10.
- Mail nobody retries within 14 days is deleted.

### 11. SES and SNS edges

No alarm on `PublishFailure` or `PublishExpired`; no redrive policy on the SNS
subscription. **Fix:** add both.

### 12. Monitoring can be off

`monitoring_enabled = false` removes every alarm and custom metric.
**Fix:** always create the loss alarms.

### 13. Large and slow emails to Gmail (found later)

- **Large emails failed every time.** The forwarder sent each email as base64
  within a JSON request, which Gmail limits to about 10 MB (inferred from which
  sizes failed, and how quickly). After three attempts they went to the
  dead-letter queue.
- **Other emails ran out of time or memory.** The function had 128 MB, nearly all
  of it in use, and often reached its 30-second timeout.
- **It was hard to tell which email failed.** Logs lasted 30 days but emails 120,
  and some failures were logged without the message ID.

**Fix:** a media upload for emails over 5 MB, 1024 MB of memory, a 60-second
timeout, 120 days of router and forwarder logs, and the message ID on every
logged failure. **Built on branch, not deployed.**

### Deliberate drops worth a decision

- Spam, viruses and DMARC rejects are dropped (`lambda/router_enrichment.py:436-438`),
  with an alarm only for a high spam rate.
- An SPF failure alone causes a bounce (`:646-649`), even when DKIM and DMARC
  pass. Forwarded mail often looks like this.
- The bounce goes to the `From` header address (`lambda/bouncer.py:158-166`), which can be forged.

## Will more retries cause duplicates?

- **Router:** SNS sends one record per run, so raising before publishing cannot
  duplicate. Two cases can: a publish that worked but timed out, and one where
  some entries succeeded. The second is solved by retrying only failed entries
  within the run, then raising.
- **Handlers:** duplicates are already possible, as every AWS hop is "at least
  once". Raise the visibility timeouts to 360 s (Gmail, built) and 360 s (JMAP).
- **Proper answer:** the delivery ledger below. A handler checks it before
  delivering and marks it afterwards. A crash between the two gives a duplicate,
  never a loss.

## Checking rules when they are saved

No code saves rules today; `docs/OPERATIONS.md` uses raw `put-item`. Add
`scripts/routing_rule.py`, which checks the action names, that the list is not
empty, targets, JSON and lower-case keys before writing. The router repeats the
checks, so a hand-written bad rule fails loudly.

## Reconciliation check and replay

**Ledger.** `DELIVERY#<sesMessageId>` items in the existing table. The router
writes the expected actions, or a final reason such as `spam`. Each handler
marks its own action done. Items expire after about 120 days. The table's TTL
setting must be turned on in Terraform and checked in each environment.

**Check.** An hourly Lambda lists `emails/`, skips anything under 2 hours old, and counts:

- raw emails with no ledger entry;
- expected actions not done and not waiting in a queue;
- emails that matched no rule.

It publishes counts only, with an alarm for any above zero and another if the check itself stops.

**Replay.** A script that:

- only reports unless told to run, and takes named message IDs with a cap;
- checks the ledger first, and sends only the missing action straight to that
  handler's queue, never back through the bus;
- leaves out bounces, as a late bounce could go to a forged address;
- uses the stored SES notice, because the real recipient and the spam results
  cannot be fully recovered from the raw email.

Inferred cost: about US$1 to US$2 a month per environment, mostly alarms and custom metrics.

## Measuring past losses

All read-only, output as counts only, well under US$1:

1. Compare hourly totals: SES received, router runs, events per rule, handler successes.
2. In hours where they differ, count raw emails by their `action` tag.
3. For the last 30 days (log retention), match message IDs from S3, router and handlers.

The bucket is versioned and keeps expired versions for 30 more days, so raw mail
can be counted, and recovered, for about 120 days rather than 90.

## Order of work

1. Router: lower-case lookup, raise on every failure, stop caching misses, and
   add the dead-letter queue and alarms (items 1, 2, 3, 6, 7, 9).
   **Built on branch, not deployed.**
2. EventBridge queue policies, retries and alarm (8).
   **Gmail rule built on branch, not deployed.** JMAP and bouncer not built.
3. Retry processor (5, 10). **Built on branch, not deployed.**
4. Handler `messageId`, visibility timeouts, SES and SNS alarms (11, 12).
   **Gmail and SES parts, the 7-day alarms (4) and item 13 built on branch, not
   deployed.** JMAP, the SNS redrive policy and item 12 not built.
5. Ledger, reconciliation and replay (4).
