# An open PLAN.md item is a finding, and a test is its referee

This widens the list of sources in ADR 0001. A tended repo's `PLAN.md` holds open items with a severity and a `file:line`, written by the owner or by an earlier review. greenkeep read none of them, while its own sources ran dry: in December 2026 only ruff findings merged, and the agent, the gate and the review stood idle.

An open checkbox item under a heading that names bugs (`Bugs`, `Баги`), which names one tracked Python file, becomes a finding of kind `plan`, with the fingerprint `plan:<digest of the item's text>`. Reading the file is deterministic: the same `PLAN.md` gives the same findings, and no model in the run writes them, so ADR 0001's rule holds for where findings come from. What the item claims is not verified by any tool. It is prose, like a hunted bug's claim, so the rule of ADR 0002 applies: the fix adds a test that fails before the change and passes after it, the gate is the one a `bug` gets, and no model has the last word on whether the item was real.

greenkeep ticks the item itself, in the fix's commit. The model may not edit `PLAN.md`: the scope check rejects such a change.

Not taken: everything outside a bugs section (plans, features, ideas, risks), items marked as the owner's to settle (owner, question, unconfirmed), items without a path or about a file that is not Python, and items that hold more than one bug (several `#N` numbers, several files, a `✅` already inside). A feature has no deterministic judge: any test of new behaviour fails on the old code, so "red before, green after" would only prove the change exists. Those stay with the owner (owner, 2026-12-10).

## Considered Options

- **An agent that works the whole PLAN.md freely**: finds and does more, but nothing decides whether it did the right thing; this is the free-roaming agent ADR 0001 rejected.
- **The model picks which items are worth doing**: a model's judgment would then be a source of findings. The parser's rules are dumb and stable instead; a wrong pick costs three attempts and one agent run, then the item is parked.

## Consequences

- An item on code no test runs is not attempted: the gate would reject every fix there. It becomes workable once the `untested` kind covers the file.
- Rewording an item gives it a new fingerprint and new attempts. That is how the owner sends a parked item back to work.
- Only checkbox items (`- [ ]`) are read; tables and numbered lists are not.
- One tick means one fixed bug, which is why an item with several bugs in it is not taken.
- A parked plan item, like a parked hunted bug, does not count toward the repo's cool-down: it says the claim was wrong, not that the repo is broken.

## Plan PRs wait for the owner (2026-12-11)

For the first weeks a `plan` finding in push mode gets its branch pushed and its PR opened, but greenkeep does not merge it: the owner does. This departs from ADR 0004. The reason: in the second dry run of 2026-12-11 the agent chose a design rule on its own (PLAN.md P5). The finding has status `proposed` until the owner merges (then `merged`) or closes the PR (then `parked`). Going back to auto-merge is one line: `Plan.merges = True`.
