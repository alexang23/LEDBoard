# 0001 - Inbound LED command messages use `cmd`, not `code_id`

Date: 2026-11-27

## Status

Accepted

## Context

The MQTT interface carried the field name `code_id` with three unrelated meanings:

1. **Inbound LED command message** (type 6): a command selector — 0 = LED query,
   1 = set one LED, 2 = set whole ports (`_handle_led_command`).
2. **Outbound board state message**: a status value — 0 = initial status,
   5 = LED update, 6 = LED query response (`LEDBOARD_*` in `config.py`).
3. **Inbound equipment state message**: a SEMI equipment event code (e.g.
   0x8003 change auto/manual, 128 alarm, 0x0019/0x0104).

Namespaces 2 and 3 are genuinely different domains that happened to share a
name, but namespace 1 is the worst case: the same field name on the same
type-6 traffic code means "which command do you want?" inbound and "what
status is this?" outbound, with overlapping value ranges (inbound query = 0,
outbound query response = 6). The GLOSSARY.md board state message entry had
to carry a warning that the two share "a completely separate namespace ...
despite sharing the name" — a sign the vocabulary itself was the bug.

The alternatives were:

- **Keep `code_id`** and rely on documentation to disambiguate. Zero cost now,
  permanent confusion for every reader of a raw message capture.
- **Dual-accept** `cmd` with a `code_id` fallback for compatibility with the
  existing sender. No hard break, but keeps the confusing name alive on the
  wire indefinitely and hides sender-side mistakes.
- **Hard rename** inbound LED command field to `cmd`, requiring the sender to
  change in lockstep.

## Decision

The inbound LED command message's field is renamed `code_id` → `cmd` as a hard
cutover: type-6 messages carrying `code_id` (with no `cmd`) are logged and
ignored, exactly like any other unknown command. The outbound board state
message's `code_id` and the equipment state message's `code_id` keep their
names. Command values 0/1/2 are unchanged.

`cmd` was chosen over a scoped name like `led_cmd` because the LED command is
the only `cmd` on the type-6 payload, and the Request-channel `cmd` (E84
`api_request` names) lives on a different message type and topic.

## Consequences

- The sender of type-6 LED commands (the external AEI system and the manual
  test tool `tests/send_aei_test_message.py`) must publish `cmd` instead of
  `code_id`. The AEI side ships this rename in lockstep with the board; until
  then, LED control from an un-updated sender silently no-ops with an
  "led command ignored" log line.
- Raw message captures are now self-describing: `cmd` inbound means "do this",
  `code_id` inbound means equipment event code, `code_id` outbound means board
  status value.
- Future readers of the code should not "fix" the asymmetry by renaming the
  outbound field: outbound `code_id` is a different namespace and its rename
  would be a separate, independent contract change.
