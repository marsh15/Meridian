# Release notes

## 1.0.0 (not released yet)

The first complete version of Meridian, a prediction market on play money.

**Trading**
- An order whose answer gets lost can be retried without buying twice, even
  after a reload.
- Prices, balances and market lists catch up by themselves after a lost
  connection, a sleeping laptop or a settlement.
- No positions are valued at the No price. They used to show the Yes price.
- Selling part of a position keeps the right cost for the rest. Existing
  positions are repaired by the upgrade.

**Markets**
- A creator can cancel an unclear market, and holders get back what they paid
  for the shares they still have. A market left unsettled for 7 days after it
  closes is cancelled the same way.
- Anyone signed in can report a market. The site owner can refund and hide it.
- One broken market can no longer take down the home page or stop others from
  closing.

**Site**
- New pages: How it works, Privacy and Contact.
- Shared links show a title and preview, search and category pages have their
  own address, and the site works by keyboard and on a phone.
- Clear messages when you are offline, signed out or the server is waking up.

**Security and operations**
- Sign-in tokens are stored hashed, so a copy of the database can't be used to
  sign in. Database connections check the server's certificate.
- The database itself refuses impossible states, such as negative cash or a
  settled market without a result.
- Backups are checked by restoring them. The live site is watched every half
  hour: that it answers, that the books balance, that markets close on time
  and that nothing crashed. It also warns when answers get slow, the database
  fills up or the AI budget runs low.
- Every request can be traced by an id, and a page that breaks for a visitor
  is reported without saying who they are.
- Killing the server in the middle of trading is tested: nothing is lost and
  no order fills twice. A runbook covers what to do when something fails.

**Upgrading** needs a backup and migrations `m0010` to `m0017`, in the order
[docs/database-operations.md](docs/database-operations.md) gives.
