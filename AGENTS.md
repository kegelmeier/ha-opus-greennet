# Working on Opus GreenNet Bridge

This Home Assistant custom integration controls real EnOcean devices through the OPUS gateway's REST API and event stream. A command can move a blind, authorize a door handle to unlock or alter a device's radio settings. Use the fake gateway for development.

## Start with the change

- Find the affected module in [Development](docs/development.md) and read the corresponding tests. For gateway behavior, check the [protocol contract](docs/quality/protocol-contract.md) and [lessons from hardware and CI](docs/quality/lessons-learned.md).
- Add a regression test for every confirmed bug. Demonstrate the failure before fixing it when reproducible. Make the smallest change that fixes the behavior, then run that test and the wider checks below. Add tests for new behavior.
- For every significant production bug or hardware discovery, review whether the regression tests, protocol contract, lessons or these instructions need updating. Put the lasting rule here and the evidence in the linked document.
- Check the supported minimum in [hacs.json](hacs.json) and the [CI workflow](.github/workflows/tests.yml). This project currently uses Python 3.14 and supports Home Assistant 2026.11.0 and newer. Check new APIs against the minimum.

## Home Assistant integration

- Keep per-entry state in typed `entry.runtime_data`. Use the existing config flows for discovery, reconfiguration and reauthentication. Verify gateway identity before updating an entry. Preserve existing entries, options and registry links.
- Distinguish temporary setup failures (`ConfigEntryNotReady`) from invalid credentials (`ConfigEntryAuthFailed`). Respect login cooldowns. Explain actionable problems through translated errors or Repairs and clear resolved notices.
- Keep blocking work off the event loop. Entity properties read cached state. Use push updates instead of polling each entity. Use the coordinator and dispatcher for updates. Register cleanup with `async_on_remove` or `entry.async_on_unload` as appropriate. Clean up tasks, timers, subscriptions and streams on failed setup, unload and reload. Test a reload with pending work.
- Preserve device identifiers, unique IDs, user-assigned entity IDs, channel suffixes, rocker events and action schemas. If a change requires migration, test existing registries, duplicates and multi-channel devices. A missing device list entry alone never justifies deleting a registry entry.
- Use the platform's entity descriptions, device classes, units and translation keys. Keep `strings.json`, English and German translations, icons and `services.yaml` aligned. Keep gateway settings entities disabled by default. Document which diagnostics are enabled and whether they generate extra traffic.
- Distinguish an unavailable device from an available device with an unknown reading. Accept valid zero and false values. Avoid redundant state writes while preserving repeated rocker events and unchanged reports needed to confirm commands.

See the [Home Assistant entity guidance](https://developers.home-assistant.io/docs/core/entity/) and the project's [quality evidence](docs/quality/quality-scale-evidence.md). The quality assessment is maintained by this project.

## Gateway traffic and commands

- In `custom_components/opus_greennet/`, keep transport, authentication and request priority in `api.py`, typed payload handling in `wire.py` and `protocol.py`, and device state in `enocean_device.py`. Entities send commands through `coordinator.py`.
- Check the device's [EnOcean Equipment Profile](https://www.enocean-alliance.org/eep/) (EEP), firmware and reported functions before exposing a capability. Validate incoming keys, channel bounds and values. Review `KNOWN_STATE_KEYS` in `const.py` for new state functions. Include the channel in multi-channel commands and test each output.
- Keep one radio request in flight per gateway. Preserve the priority order of commands, queries and background checks. Bound retries, timeouts and scan traffic. Cancel obsolete checks and stop background work when the entry unloads. Keep reconnect backoff and stream limits intact.
- **Never replay a physical command after an uncertain result.** A timeout can follow successful delivery. Report the uncertainty and use bounded status reads where supported. A gateway acknowledgment alone cannot confirm physical state.
- Keep estimates separate from reported values. Scope feedback to the correct gateway, channel, field and command. Expire unconfirmed estimates without discarding newer reports. Test delayed, missing, repeated and out-of-order feedback.

## Security and live installations

- Follow [SECURITY.md](SECURITY.md) for private reporting and redaction. Treat gateway strings as untrusted. Keep credentials, tokens, EURIDs, QR labels, addresses and identifying data out of public logs, fixtures, screenshots and PRs. Test full diagnostic output for leaks.
- Never send credentials to an unverified destination. Preserve discovery consent and WebUI certificate confirmation. Keep tokens in memory and handle expired sessions separately from permission failures.
- Check the calling user's Home Assistant permissions for actions that target devices directly. Keep device settings write access opt-in. Recheck write access at dispatch if a request waited in a queue. Restrict changes to settings the device reports.
- Keep Home Assistant removal local. Gateway deletion needs a separate explicit confirmation and a clear warning about associated devices. Never infer consent from write access or repeat a deletion after an uncertain response.
- **Get explicit authorization before disruptive live tests.** This includes physical movements, configuration writes, thorough scans, gateway restarts and deletion. Agree on the target and scope, capture a baseline, identify a rollback or explain irreversible effects, and stop on unexpected outages. A Home Assistant backup cannot restore deleted gateway devices.
- For an authorized installation, verify the package against the tag, preserve the previous build and check configuration before restarting Core. Verify the loaded version, gateway stream, entity availability and logs afterward. Record hardware, firmware and observed behavior separately from simulated results.

## Tests and contributions

1. Start from current `main` on a focused `feat/`, `fix/` or `docs/` branch. Use a beta base when the work targets that beta. Keep unrelated work out of the PR.
2. Run focused tests with `python -m pytest -v tests/test_<area>.py`. Use the in-process [fake gateway](tests/fake_gateway.py) with real Home Assistant Core. Assert outbound request counts, payloads and resulting entity state. For timing bugs, control the order of events with explicit synchronization.
3. Before pushing, follow [Running the checks](docs/development.md#running-the-checks), including Ruff, strict mypy, the full pytest suite and coverage checks. CI tests the fixed reference and latest stable Core, repeats lifecycle and race tests, and checks Hassfest, icons and HACS. Keep coverage at least 97% overall, above 95% per module and 100% in the config flow.
4. Update the [README](README.md) and relevant pages for user-visible changes, especially [devices and actions](docs/devices.md), [upgrade instructions](docs/upgrading.md) and [troubleshooting](docs/troubleshooting.md). Update quality evidence when a claim changes.
5. Use a concise PR title such as `fix: preserve newer dimmer feedback`. Explain the problem, changes and tests. Include hardware limits and remaining uncertainty. Review contributor changes against the target branch, vendor documentation for the relevant firmware, and actual test results. Credit contributors and testers.
6. Keep ordinary PRs free of version bumps and changelog entries. Use a PR to merge into `main`. Check the latest commit, CI results and review feedback before merging.

## Preparing and publishing releases

- Keep release preparation separate from feature and fix PRs. Use patch versions for fixes, minor versions for features and major versions for breaking changes. Match the manifest version to the tag without the leading `v`, for example `1.3.0b8` and `v1.3.0b8`.
- Confirm the intended commits, stable backports and excluded experiments. Review the diff against the previous stable and final beta. Test the actual candidate. Keep beta releases marked as prereleases, describe what to test and leave the stable release as latest.
- **Publish only with explicit authorization.** Verify the final commit, checks and notes. After the [release workflow](.github/workflows/release-asset.yml) completes, download the public ZIP, check its manifest and compare every file under `opus_greennet/` with the tagged component.
- Keep beta cleanup separate. When requested, archive and verify the superseded prerelease notes and assets first. Remove only the requested prereleases and preserve tags, branches, stable releases and active beta series.

## Stable release notes

Use the [1.2.0 release](https://github.com/kegelmeier/ha-opus-greennet/releases/tag/v1.2.0) as the template for stable releases. Write for someone upgrading from the previous stable version. Review the full change set, beta feedback and any intervening patch releases. Summarize each user-visible change once.

Open with a short summary of the main benefits. Thank contributors and hardware testers by verified GitHub @handle. Credit specific work in the relevant bullets and link to the PR, issue or hardware report where useful.

Use these level-three headings in order. Keep the bullets concise and lead with the user-facing name or effect in bold.

1. `### Requirement` — Give the minimum Home Assistant version, installation or update path and restart instructions.
2. `### Before you update` — Explain required actions, defaults, disabled entities, write permissions, migration steps and irreversible effects. Separate hardware observations from simulated tests.
3. `### Added` — Explain how to find and use new features, including prerequisites and exact entity or action names.
4. `### Changed` — Explain what existing users will notice and how to adapt their setup or automations.
5. `### Fixed` — Describe the symptom and the corrected behavior.
6. `### Known limitations` — Include confirmed constraints, hardware verification gaps and available workarounds. Give firmware and device details where relevant.
7. `### Unchanged` — Confirm relevant continuity for existing installations, including any differences from the final beta. Verify compatibility claims against the actual files and tests.

Keep the dated `CHANGELOG.md` entry and GitHub release body in sync. Use absolute links that work on GitHub Releases. Before publishing, verify the version, contributor handles, links and defaults. After publishing, read back the release and verify the downloadable ZIP against the tag. For corrections to published notes, update the release body and changelog without moving the tag or replacing the package.
