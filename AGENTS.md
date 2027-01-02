## Security exceptions

Handle vulnerabilities in this order, including findings outside Kaede's current runtime paths.

1. Prefer the latest stable vendor release whenever the upgrade is straightforward and compatible. Prioritize vulnerabilities that affect Kaede. Verify the changed behavior and rescan.
2. If no fixed release is available and Kaede is affected, build a temporary patched image for a container or backport the fix for a package. Record the advisory, workaround and criteria for returning to upstream in the temporary security fixes section of TODO.md.
3. Use an exception only as a last resort. Document it in EXCEPTIONS.md, alert the user to the affected scope and remaining risk, and wait for explicit user approval before committing or pushing changes that introduce or expand an exception.

- Once per new chat, the first time you read this file, read [EXCEPTIONS.md](EXCEPTIONS.md) and research every active exception. Do this regardless of the requested task. Do not repeat the review on later turns, rereads, or context compaction in the same chat.
- Check current upstream advisories and package registries for released fixes. Report any available fix to the user in that chat, even if the task is unrelated or a transitive dependency prevents an immediate upgrade. Include the package, CVE or advisory ID, fixed version, source link, and any upgrade blocker. Flag withdrawn advisories and say if a check could not be verified.
- When adding or changing an audit exception, update EXCEPTIONS.md with the date added, affected package and versions, CVE (or advisory ID if none), CVSS score and version, Kaede-specific impact, scope, and removal criteria.

## UI and Cosmetics

- Design for regular users. Use familiar controls and plain language, and keep implementation details out of the interface unless they help users make a decision.
- Make interactive elements obvious: buttons should look like buttons, and their labels should clearly describe what happens when clicked.
- Make actions available only when they are valid and useful in the current state. For example, once a feature is enabled, disable or replace its Enable button with an enabled status or a Disable action. Disable actions with unmet prerequisites and prevent duplicate clicks while an action is in progress; enforce disabled behavior, not just disabled styling.
- Make control states clear, including enabled, disabled, selected, and loading states. Explain why an action is unavailable when the reason is not obvious.
- Keep components visually balanced. Align related elements evenly and use consistent spacing and padding. Give content enough breathing room, group related controls naturally, and avoid cramped content, excessive empty space, or lopsided layouts.
- Size controls, icons, text, and containers to suit their content and importance. Keep comparable controls consistent, use comfortable click and touch targets, and avoid awkwardly oversized or undersized elements. Adapt sizing and padding to smaller screens without clipping content or crowding controls.
- Make the next action easy to find with a clear visual hierarchy. Avoid confusing layouts, ambiguous icons, and clutter.
- Check affected screens at desktop and mobile sizes for alignment, balance, padding, sizing, readability, and obvious controls before considering UI work complete. Verify that available actions match the current state and that interactions feel natural.

## Testing

- Leave Rust compilation and mobile builds/tests to CI/CD by default. Do not run local `cargo build`, `cargo check`, `cargo clippy`, `cargo test`, native mobile build scripts, `flutter build`, `flutter run`, or `flutter test` unless the user explicitly requests local native validation. This also applies to Make targets that invoke them (`desktop-check`, `desktop-lint`, `desktop-test`, `desktop-build`, `desktop-dev`, and `mobile-check`).
- Use non-compiling local checks such as Rust/Dart formatting and static source review instead, and report which validation was deferred to CI. Keep CI/CD build and test coverage enabled.
- Add tests only when they provide meaningful coverage for new behavior, a regression, or a material risk. Do not add tests merely because a file changed or to mirror implementation details.
- Review existing coverage first. Extend an existing test when the new case fits its purpose and remains easy to understand; avoid duplicating scenarios or assertions across tests.
- Keep tests focused, fast, and deterministic. Use the smallest setup and lowest-cost test level that reliably verifies the behavior, and avoid unnecessary fixtures, mocks, or dependencies.
- Run checks appropriate to the change. Broaden or repeat testing only when changes, failures, or unresolved concerns justify it.
- When the user explicitly invokes the cifix skill, local compilation, builds and tests are permitted despite the default CI-only verification policy. All other repository instructions remain in effect.

## Documentation

- Create or update documentation only when developers, administrators, or end users need it to build, configure, operate, maintain, or use the application. Do not create documentation merely to accompany a change.
- Do not create planning documents, decision records, implementation diaries, progress reports, or summaries of the work unless the user explicitly requests them. Keep task planning and status updates in the conversation.
- Update relevant existing documentation before adding a new file. Keep instructions concise, actionable, and appropriate for their audience; avoid duplicate content and information already clear from the code or interface.

## User Input

- When calling the `request_user_input` tool, never set `autoResolutionMs`. Wait for the user to answer explicitly.
