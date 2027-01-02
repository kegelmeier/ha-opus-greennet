# Lessons from OPUS hardware and CI

Use these cases when reviewing a change or designing a regression test. Keep observations specific to the tested firmware and equipment. See the [protocol contract](protocol-contract.md) for wire formats and the [project instructions](../../AGENTS.md) for the development workflow.

## A moving blind can report its destination

On Becker D2-05-02 blinds, a status query during travel could return the target while the motor was still moving. Using that answer to measure travel time produced misleading results. In [four beta 8 stops on two blinds](https://github.com/kegelmeier/ha-opus-greennet/issues/187#issuecomment-8117775298), the estimated stop position was visible immediately and the motor report refined it without a jump to the starting position.

- Prefer the gateway's travel time. Use the local value only when needed. Delay the first check until after expected travel when the duration is known.
- Test both directions, a stop with an unknown starting position, and another controller querying the motor during travel. Never turn a partial run into a full travel time measurement.

See [cover movement](../../tests/test_cover_movement.py) and [local travel time](../../tests/test_local_travel_time.py).

## Acknowledgment, delivery and feedback are different

A timeout after sending leaves the outcome unknown. A second command could move the device twice. The gateway can also return `header.httpStatus = 201` for deferred delivery to a sleeping device. The deferred path is covered in simulation. Which devices use it in practice remains unverified.

- Check that a timeout sends only one physical command. For deferred delivery, keep the reported state and wait for feedback without starting an estimate or scheduling status checks.
- Test a dimmer brightness estimate expiring after a newer on/off report. The switch report must survive. Similarly, a tilt report cannot confirm a blind's position. Keep a pending read if it is still needed when the radio becomes free.

See [status checks](../../tests/test_coordinator_status_checks.py), [deferred delivery](../../tests/test_soft_smart_ack.py), [state ownership](../../tests/test_state_ownership.py) and [feedback matching](../../tests/test_reconciliation_feedback.py).

## A waiting command can belong to the past

Commands wait for one radio. By the time one is sent, a newer one may be waiting for the same output. This was found in simulation.

- Let the newest command for an output have the last word. Test an automation and a person behind a long read.
- A stop overtakes other devices, never an earlier command for its own. Until the gateway has taken it, the run may go on: keep asking where it ends.

See [the order of commands](../../tests/test_late_commands.py) and [urgent commands](../../tests/test_urgent_commands.py).

## A stale response can invalidate a renewed session

On WebUI 2026, two requests can use the same token. If one renews the session before the other returns a 401, clearing the current token on every 401 discards a valid login. Compare the failed request's token with the current one. Preserve the replacement and never replay a physical command. Exercise both ordinary requests and the event stream in the [stale 401 tests](../../tests/test_webui2026_stale_401.py).

## Permissions can change while a request waits

An action that accepts a device ID can bypass Home Assistant's usual entity targeting. Check the caller's control rights for the intended device or cover. Separately, a user can disable device settings writes while an authorized operation waits for the radio. Queue the operation, revoke write access, release the queue and assert that no write reaches the gateway.

See [action permissions](../../tests/test_service_actions.py) and [queued writes](../../tests/test_write_access.py).

## Local removal and gateway deletion have different consequences

Deleting a host on the gateway can remove its associated devices, settings, states and calendars. Removing a device from Home Assistant must leave the gateway untouched. Use the fake gateway to test an unchecked confirmation, a read-only refusal, a host dependency (3808), revoked access and a lost response. Verify that only an explicit group confirmation can escalate a dependency refusal to forced deletion.

See [device removal behavior](../devices.md#removing-or-replacing-a-device) and [gateway deletion tests](../../tests/test_remove_device_on_gateway.py).

## Match the device before restoring

While testing [#257](https://github.com/kegelmeier/ha-opus-greennet/pull/257) for
1.4.0 beta 2, the fake gateway returned another D2-05-02 blind during the
final check. Both devices had identical settings. Comparing the proposed
changes alone let the second blind receive the name, configuration and links.
This was a simulated failure. The [restore tests](../../tests/test_backup_restore_races.py)
now require no writes on an ID mismatch and no confirmation from a different
device after a write. Two missing profiles cannot establish a match either.

## A restore preview can outlive a deleted backup

During simulated testing of [#260](https://github.com/kegelmeier/ha-opus-greennet/pull/260),
a new check read the backup while file deletion was pending. The check finished
after deletion and its preview could still be confirmed. Invalidate the old
preview and block new jobs until the worker finishes deleting the file and
clearing its reminders. Cancelling the caller cannot stop the worker. The
[deletion tests](../../tests/test_backup_open_parts.py) cover cancellation and
failure as well as a successful deletion.

## A scan coincided with an outage

During one experimental thorough backup in [PR #242](https://github.com/kegelmeier/ha-opus-greennet/pull/242), the gateway went offline and its reported uptime reset. The first pass saw timeouts interspersed with successful reads. The large retry batch came **after** the disconnect. The observations do not establish that the scan caused a restart. Uptime alone cannot distinguish a gateway service restart from a full reboot.

For future bulk reads, pace requests, bound retry rounds and pause on repeated failures. Stop on lost connectivity and surface incomplete results. Simulate timeouts and disconnection before a live test. On an authorized run, record request timing, queue depth, availability and uptime. Compare redacted gateway service and system logs around the outage before assigning a cause. This experiment was outside the 1.3.0 release.

## Thorough backup on firmware 1.21.31

In [beta 3 testing](https://github.com/kegelmeier/ha-opus-greennet/pull/260#issuecomment-8172307696)
a scan completed without disconnecting. A gateway with no heating devices
returned HTTP 500 for the heating query. The same query on [firmware
1.21.30](https://github.com/kegelmeier/ha-opus-greennet/pull/260#issuecomment-8177528014)
returned an empty list. Keep the query and report any failure if even one
device might need a calendar.

In beta 4 testing the backup was still marked incomplete on that gateway. Its
Becker blinds list two profiles, D2-05-02 and D1-6C-00. The second one is
Becker's own (manufacturer ID 0x06C) and was unknown to the check. It now counts
as no heating zone only next to a known blind profile.

A Becker D2-05-02 blind returned HTTP 502 on all three reads. The gateway
reported `WrongSecureCode`. A 502 alone cannot identify the cause. The
[simulated tests](../../tests/test_backup_gateway_engine.py) require a fresh
status for the same device before skipping retries or saving that explanation.

## HACS reported an invalid file that passed unchanged

On [PR #250](https://github.com/kegelmeier/ha-opus-greennet/pull/250), [HACS failed](https://github.com/kegelmeier/ha-opus-greennet/actions/runs/52133249109/job/161204812307) and [the retry passed](https://github.com/kegelmeier/ha-opus-greennet/actions/runs/52133249109/job/161206803652) on the same commit. The file matched the passing release build. The cause was unconfirmed.

Read the failing job and check the exact ref, retrieved file, JSON and schema. Distinguish warnings from the failing validation. If the evidence suggests a transient failure, retry the failed job once the workflow finishes. Investigate repeated failures before changing the manifest or CI.

## Adding a lesson

Describe the symptom, integration version, firmware and EEP where known. Distinguish a hardware observation, vendor statement, simulated test and hypothesis. Link the smallest useful public evidence and describe the behavior a regression test should protect. Follow the [security policy](../../SECURITY.md) when sharing details. Update an existing entry when new evidence changes the conclusion.
