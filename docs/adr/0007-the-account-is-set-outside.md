# Which account pays is set outside greenkeep; the work account only for a set time

Replaces ADR 0005.

ADR 0005 said that inside `login_hours` a call is direct and the owner's Team seat pays, and outside them OmniRoute's `claude` connection, the personal account, pays. Checked on the server on 2026-12-10: the direct token in the unit's environment (`CLAUDE_CODE_OAUTH_TOKEN`) was the personal account's. Both routes billed the same account, so the "Team window" never spent the Team seat there. The route outside the window depended on OmniRoute's login, which died twice (2026-09-23, 2026-11-30) and the second time cost a week of runs.

Decision (owner, 2026-12-10):

- greenkeep calls `claude -p` with whatever login its environment holds. It knows nothing about accounts; which one that is belongs to the deployment.
- The work account pays only while its token is within the unit's reach. It gets there by a deliberate step and always with an end, by default Friday 02:59, before the seat's weekly limits reset at 03:00. On the owner's server that is a second, optional `EnvironmentFile` the unit reads last; a timer moves it in on Thursday 19:59 and out on Friday 02:59, and after a set last date deletes it. The scripts live with the deployment, not in greenkeep.
- A boost with an end time and a budget goes with such a window. greenkeep's part is two flags: `--boost HH:MM --budget N` switches the boost on and starts a run at once, `--stop` stops the run and pauses.
- `login_hours` stays what it mechanically is: the hours in which calls are direct instead of going through OmniRoute. It does not choose the account and it is not a lock: it switches on by itself every week.

## Considered Options

- **`login_hours` as the window**: it starts by itself every week for ever, cannot say "until this date", and says nothing about which token is in the environment.
- **greenkeep holds two tokens and picks one**: a public tool would carry one owner's billing rules, and the work token would be within reach all week.

## Consequences

- Taking the token away does not reach a run that has already started: a process reads its environment once. So the step that removes the token also stops the run, and the hourly timer starts the next one on the personal login. Without that, one call in flight at 03:00 can finish on the work account (the agent runs up to 30 minutes), and with `login_hours` gone the whole run would.
- A run stopped in the middle of a pull request must leave nothing the next run cannot pick up. The tests pin the cases of a fix and of a heal; the pull request of a hunted bug killed before its merge is still open in PLAN.md.
- Open, the owner's word: drop `login_hours` on the server, so every call is direct on the personal token and nothing depends on OmniRoute's login.
- An event records whether a call was direct (`login`), not which account paid; that is known only from the window's times.
