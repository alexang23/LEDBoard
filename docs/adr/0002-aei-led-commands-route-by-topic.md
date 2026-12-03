# 0002 - AEI LED commands route by topic; the wire message carries no `type`

Date: 2026-12-03

## Status

Accepted

## Context

Inbound AEI LED commands were selected by a payload property: a message with
`type` 6 was routed to `_handle_aei_message` in `mqtt_svc2` and to
`_handle_led_command` in `LEDButton.data_process`, and the HTTP LED router
(`routers/led.py`) injected `type: 6` into its payloads to reuse that path.
The external AEI system now sends its LED commands without a `type` property
at all, so payload-based selection can no longer work. Meanwhile the board
publishes its own outbound messages (board state, LED update, button press,
event) non-retained to `{MQTT_TOPIC}/LEDBoard`, so receiving commands on that
same topic would echo every outbound message back into the command handler.

The alternatives were:

- **Keep a `type`-based contract** and have the AEI side add the property
  back. Contradicts the AEI side's message format and keeps a property whose
  only inbound job was routing.
- **Reuse `{MQTT_TOPIC}/LEDBoard` for inbound commands** and guard against
  self-echo by dropping payloads without `cmd` at the ingress. One less
  topic, but the command topic doubles as the board's outbound loopback and
  the guard leans on payload shape again.
- **Dedicated command subtopic** (`{MQTT_TOPIC}/LEDBoard/cmd`): topic-based
  routing, no self-echo, no payload property needed.

## Decision

AEI LED command messages are routed by topic: `MQTTSvc.on_message` dispatches
messages ending with `{MQTT_TOPIC}/LEDBoard/cmd` to `_handle_aei_message`,
and `connect_MQTT_service` subscribes to that topic. The AEI command message
on the wire carries no `type` property; `cmd` (0/1/2) is its only selector
(see ADR 0001). Inside the application the operating mode, not a payload
property, selects the LED command path: `LEDButton.data_process` routes to
`_handle_led_command` when `DEVICE_TYPE` is 1 (AEI mode), and the HTTP LED
router no longer injects `type: 6`. GYRO-300 mode (`DEVICE_TYPE=0`) behavior
is unchanged.

## Consequences

- The AEI sender must publish LED commands to `{MQTT_TOPIC}/LEDBoard/cmd` in
  lockstep; a legacy `type`-6 payload on the base topic is logged and
  excluded by the IPC path.
- No self-echo: outbound board state / event messages keep publishing to
  `{MQTT_TOPIC}/LEDBoard`, which is not subscribed.
- LED command handling (MQTT and HTTP) is an AEI-mode-only construct; in
  GYRO-300 mode such payloads are no-ops at the device layer.
- Outbound messages keep their `type` traffic code (6 in AEI mode, 4 in
  GYRO-300 mode); the asymmetry with the typeless inbound command is
  deliberate and must not be "fixed" by re-adding `type` inbound.
