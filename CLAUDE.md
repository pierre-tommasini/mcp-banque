# mcp-banque: context for Claude Code

## The project in three sentences

A read-only MCP server over European bank accounts, through the aggregator Enable Banking. It reads balances and transactions, looks for an expected transfer, and extracts the text of PDF statements. Its point: never answer "not found" when the search was incomplete.

## Non-negotiable rules

1. **Read-only by construction.** No tool initiates a payment, ever. The code and its tests hold this rule: Claude's permission settings do not bind the server's process.
2. **No real data in the repository.** No account, statement or bank response, not even quoted from an error message. Tests use the fake transport, fabricated statements, or the aggregator's sandbox.
3. **An agent never opens a session and never calls a real account from here.** The session command is run by the account holder. Tests marked `sandbox` read a key and a session: run them only when asked to.
4. **Secrets stay out of git and out of the conversation.** Never open `.env`, `secrets/`, a `.pem` file, `.mcp-banque/` or a profile folder.
5. **Never a wrong "nothing".** A change to the search or to the coverage comes with a test showing what happens when the read is partial.

## Architecture

- `mcp_banque`, the server: five read tools; `GET` only, on a closed list of paths. One module talks to the network: `enablebanking/client.py`.
- `mcp_banque_session`, the command that opens a session, holding the project's only two `POST` requests. The server never imports it.
- `enablebanking/adapter.py` turns responses into domain types. An unreadable operation is set aside and counted, never guessed.
- `matching.py` is pure logic (no network, no disk). `service.py` checks the arguments, guards the environment and computes the coverage. `statements.py` never touches the network.
- `profile.py`: without `--profile`, the sandbox only. The value `production` in a `profile.toml` is the only road to a real account, and it is refused from a git working copy.

## Commands

- Install: `uv sync`
- Tests: `uv run python -m pytest -q`
- Lint: `uv run ruff check .`
- Leak check: `uv run python scripts/controle_fuite.py --suivis --generiques-seulement`

## Working here

Test first. Never announce a success without the command and its output. Error codes (`errors.py`) are stable: adding one is fine, renaming one is not.

## Not decided by Claude alone

Adding a tool that writes anything at the bank or the aggregator; connecting a real account; publishing a version.
