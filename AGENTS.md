# Opus GreenNet Bridge release notes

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
