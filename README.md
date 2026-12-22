# mcp-banque

*[Version française, plus détaillée](README.fr.md)*

An MCP server that lets an AI agent **read** European bank accounts through [Enable Banking](https://enablebanking.com/), and that refuses to say "the payment has not arrived" when its search was incomplete.

## The problem

Ask an agent "did the 850 euros from Example Ltd arrive?". It lists the transactions, does not see them, and answers "no". But the list may have been cut: a page limit was reached, one operation could not be read, or the bank only serves the last 90 days and says nothing about it. "I did not see it" became "it is not there", and someone gets chased for a payment they already made.

`find_expected_transfer` keeps the two apart. It has three verdicts:

| Verdict | Meaning |
|---|---|
| `found` | Exactly one of the transactions read meets every criterion you gave. It is booked or pending, and dated inside the period. If `coverage.complete` is false, another match may exist |
| `candidates` | Several do; or some meet only part of the criteria; or the only match is doubtful: rejected, undated, dated outside the period, or matching a text only once spaces and hyphens are dropped. Each one comes with the criteria it meets |
| `not_found` | Nothing meets any criterion, **and** the period was read in full, **and** it is assured |

When nothing matches but the last two conditions do not hold, there is no verdict. The tool returns an error instead:

- `incomplete_search`: a page was left unread, or an operation could not be read.
- `period_not_assured`: the period starts before the date from which the bank is assumed to serve its history. The message gives the date from which a new search can be firm.

"Assured" is this project's own cautious rule, not a proof and not a promise of the bank: the last 90 days, a history length banks commonly limit themselves to, or further back when an older booked operation was actually read. Every answer carries a `coverage` object that says what was read; `coverage.complete` is true when every page was read and no operation was set aside.

## Status

- Version 0.3.0. Tested without network against a fake bank, and by hand against Enable Banking's sandbox (last on 22 December 2026), with fictitious data.
- Used by its author on a personal account at one real bank; other banks may behave differently. The project's tests never touch a real account: see [Real accounts](#real-accounts) before connecting yours.
- Independent project, not affiliated with or endorsed by Enable Banking.
- Other public MCP servers use Enable Banking too. This one is narrow on purpose: read-only, and careful about "no".

## The five tools

| Tool | Returns |
|---|---|
| `list_accounts` | The session's status and end date; each account's identifier, name, currency, type and masked number |
| `get_balances` | One account's balances |
| `list_transactions` | One account's transactions over a period, with what the read covered |
| `find_expected_transfer` | The verdict above, over every account of the session unless you name one, from an amount (and its tolerance and currency), a counterparty or a remittance text |
| `read_statement` | The text and tables of a PDF statement in the folder set by `MCP_BANQUE_STATEMENTS_DIR` in `.env`. No interpretation, no character recognition |

**Read-only by construction.** The server sends `GET` requests only, to one fixed host, on a closed list of five paths, and tests hold that (`tests/test_read_only.py`). Opening a session needs two `POST` requests: they live in a separate command that you run yourself, and that the server never imports.

## Install

You need [git](https://git-scm.com/), [uv](https://docs.astral.sh/uv/) and an MCP client; the examples use [Claude Code](https://claude.com/claude-code). uv installs Python 3.12 by itself. From the folder where you cloned or unpacked the project:

```
uv sync
uv run python -m pytest -q
```

The tests need no account and no network. A few are skipped, depending on your system (symbolic links, file modes); none should fail.

## Try it on the sandbox

The sandbox is free and holds fictitious data only. Steps 1 and 2 happen in Enable Banking's [control panel](https://enablebanking.com/cp).

1. **Register an application.** Sign in with your e-mail address (a first sign-in creates the account), open *API applications*, and register an application: environment **Sandbox**, key **generated** by the browser, redirect URL `https://localhost/callback`. Your browser downloads a private key named `<application id>.pem`.
2. **Load fictitious data.** In the control panel, open *Mock ASPSPs* and load accounts and transactions for the bank named `Mock ASPSP`, country FI. The [sandbox documentation](https://enablebanking.com/docs/api/sandbox/) explains how and provides a synthetic data set; any set will do. Its operations may be several years old: that is fine. Without data, step 4 fails with `invalid_request`.
3. **Configure.** At the root of the project, create a `secrets` folder and put the key in it. Copy `.env.example` to `.env`, and replace `00000000-0000-4000-8000-000000000000` with your application id in **both** lines that carry it; the second is the path of the key. Leave the other lines as they are. Save the file as UTF-8. Git ignores the key and the `.env`.
4. **Open a session**, yourself, in a terminal: it waits for an address you paste, and an agent has no business doing it.

   ```
   uv run python -m mcp_banque_session open --bank "Mock ASPSP" --country FI
   ```

   Open the printed address and follow the mock bank's screens to authorise the access; never type real bank credentials there. The browser then lands on a `localhost` page that does not load: that is expected. Copy the full address from the address bar and paste it into the terminal. The command ends with `Session opened: …`. The session is saved in `.mcp-banque`, ignored by git, and lasts 30 days; run the command again to renew it.
5. **Register the server** in Claude Code, from the folder where you want to use it (any folder; `local` scope ties the server to that one):

   ```
   claude mcp add --scope local mcp-banque -- uv run --directory "<absolute path of the project>" python -m mcp_banque
   ```

   `claude mcp list` should show `mcp-banque` as connected. Start a new Claude Code session in that folder.

Then ask, for instance:

- "List my accounts, and their transactions since January 2020." Pick a credit for the next question.
- "Did a transfer of *that amount* from *that name* arrive in *the month of that credit*?" You should get `found`, or `candidates` if several look alike.
- "Did 123456.78 arrive in the last 30 days?" You should get `not_found`: the period is recent and was read in full.
- "Did 123456.78 arrive since January of last year?" You should get `not_found` only if the sandbox served a transaction that old; otherwise `period_not_assured`, with a date.

For another MCP client, the command is `uv` and the arguments are `run --directory <absolute path of the project> python -m mcp_banque`.

If something fails, the error carries a stable code: `config_incomplete` (the `.env` or the key), `session_missing` or `session_expired` (run step 4 again), `application_inactive` (check the application in the control panel), `rate_limited` (banks often allow only a few reads a day: try again later). The full list is in `src/mcp_banque/errors.py`.

## Real accounts

Without a profile, the server refuses anything but the sandbox. A real account needs a *profile folder*: a settings file, the key and the session, kept outside any git repository and any synchronised folder. It also needs a copy of the code without its `.git` folder, so that code being edited never reaches a real account. The [French README](README.fr.md#profil) gives the procedure. Read this first:

- Enable Banking's [terms](https://enablebanking.com/terms/), as read on 22 December 2026, limit free production use to accounts **you** linked yourself, for evaluation or the personal use of private individuals. Business use needs an agreement with them. Register your own application; do not share it. Check the current terms.
- What the tools return goes to your MCP client, hence to the AI model behind it: names, amounts and remittance texts included.

## Known limits

- One real bank so far: see [Status](#status).
- `not_found` means "not among the operations the bank served just now". A transfer sent today may not show yet, and not every bank serves pending operations.
- Only the accounts of the current session are searched. With linked accounts, an account you did not link is missing without a word. One session is one bank; opening another replaces it.
- An amount given without `currency` matches in any currency.
- Case, accents and line breaks do not matter in a text search. A difference of hyphens or spaces (`FAC-2026-0123` for `FAC20260123`) gives `candidates` with `approximate_text`, never `found`. So does a word that the bank cut at the end of a line. Spelling and word order matter: a misspelt name, `Doe Jane` for `Jane Doe`, or `Müller` for `MUELLER` matches nothing. Give the amount too.
- Account numbers are masked, free text is not: remittance lines and PDF statements come out as they are.
- Remittance texts and statements are written by third parties. The tools tell the agent to treat them as data, not instructions; that is advice, not a barrier.
- Proxy settings in the environment are ignored: behind a mandatory proxy, the server cannot reach Enable Banking.
- The refusal of synchronised folders relies on a list of names (`src/mcp_banque/paths.py`). If you use Claude Code inside this repository, `.claude/settings.json` denies it `~/OneDrive`; add the name of your own synchronised folder if it is another one.

## Contributing

Issues and pull requests are welcome. **Never paste a tool's output, an account number, an authorisation address or a key**: an error code, or a `set aside: <field> <problem>` line from the server's error output, is enough. A commit hook runs a leak check (`fuite` is French for leak). To set it up, copy `config/fuite.example.toml` to `config/fuite.toml`, put in it what must never be committed (your name, your folders), then run `uv run python -m pre_commit install`.

## Licence

[MIT](LICENSE).
