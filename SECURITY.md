# Security policy

## Scope

Meridian is a portfolio project: a prediction-market exchange that runs on
play money. There are no real funds, no payment details, and no real-world
payouts. The hosted demo (https://meridian-8j09.onrender.com) is a
free-tier deployment with demo accounts; do not put anything sensitive in
it, and do not reuse a real password there.

That said, correctness and abuse resistance are part of what the project
demonstrates, so reports are welcome. Interesting classes include:

- authentication or session flaws, and cross-account data access
- ways to mint balance, bypass the double-entry ledger, or make
  `/api/ledger/reconcile` disagree with balances
- ways to trade a market you created, or to resolve one you did not create
- rate-limit bypasses, injection, XSS/CSRF, SSRF through the intelligence
  layer's retrieval, or secrets exposure

Out of scope: volumetric denial of service against the free-tier host,
findings that need physical access or a compromised dependency with no
Meridian-specific impact, and social engineering.

## Reporting

Please report privately rather than in a public issue: use GitHub's
"Report a vulnerability" (Security tab, private vulnerability reporting) on
https://github.com/marsh15/Meridian. Include what you found, steps to
reproduce, and the impact you expect. This is a one-person project, so
expect an acknowledgement within about a week and fixes on a best-effort
basis. Reports are credited unless you prefer otherwise.

## Supported versions

Only the current `main` branch is maintained.
