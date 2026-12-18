# Review rules — course-supporter

Write every finding in Ukrainian. Keep code identifiers, file paths and quotes from the code exactly as they are.

## What counts as Important

Treat a finding as Important when the change can:
- show one school's (tenant's) data to another, or let one user act as another;
- lose, double-charge or wrongly hold money or units;
- let a student's or author's file bypass the file checks, or let file content reach the model as if the platform wrote it;
- stop a worker or the API for everyone (memory, disk, a blocked event loop);
- break a deployment, a migration or a rollback.

## Project rules to enforce

1. **Tenant isolation on tree walks.** Every recursive CTE or iterative subtree resolver over tenant-owned tables filters `tenant_id = :tenant_id` in both the base query and the recursive step. The same applies to application-side tree-walk helpers.
2. **Exemptions by scope, never by shape.** A grep or AST guard that forbids a class of writes or calls may exempt exactly one legitimate owner, identified by identity or location (this class and method; a node inside the body of X). An exemption of the form "calls that look like this are allowed" is a finding.
3. **Explanations match the code after the change.** Docstrings, comments and names of every changed function and module must describe the code as it is after this pull request. When a mechanism is removed or replaced, prose elsewhere that still describes it is a finding.
4. **Processors do not write intermediate state into the `jobs` row mid-pipeline.** Large inter-stage data goes through Redis; progress goes through the orchestrator.
5. **Tests use representative fixtures.** A test that passes input through a content detector (charset sniffer, parser, magic, model) uses realistic size and shape. A test for an allow-list covers every element of the list.
6. **Messages to people name the reason and the action.** A refusal shown to an author or a student says what happened and what the person can do, without internal terms. The server sends a reason code; it does not send internal check names or raw error text.
7. Comments explain why, not what. Docstrings and comments are in English.

## Recurring defects from the December 2026 code review — check every change for them

- **A limit applied after the action it should bound.** Examples found: archive size checks after reading all headers; an attempt counter raised before the password check; a password hash computed before the reset token is checked; disk cleanup only after a successful build. The bound must come before the expensive or dangerous step.
- **A docstring that promises protection the code does not give.** Examples found: "validated at startup" (never called at startup), "never stored" (stored in Redis), "skipped entries are never extracted" (false for tar.gz). Check every such promise against the code.
- **One bad file rejects the whole submission in soft mode**, which exists precisely to set bad files aside and review the rest.
- **A derived list copied a second time by hand**, outside the check that keeps it in sync.
- **Invisible characters written literally in source.** Use escapes such as "\u200b".
- **Blocking work on the event loop.** Decoding, hashing or parsing large input inside `async def` without a thread or an input bound.
- **File content treated as platform text.** File names and file text (including newlines in names) must be escaped before they enter logs, error messages or prompt blocks that the prompt calls platform-written.
- **Secrets or student text in logs and error messages.**

## Migrations and deployment

- A migration must be safe while old workers still run: set a lock timeout; avoid long table locks.
- Exactly one alembic head.
- In workflows, every `uses:` is pinned to a full commit SHA; secrets are never interpolated into script text.
