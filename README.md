# Aasmaan live snapshots on GitHub Actions

Owned infrastructure replacement for the Jarvis 5 minute cron.
Public repo recommended: Actions minutes are free and unlimited for public
repos. This code contains no secrets. The Cloudflare token lives only in
GitHub Actions secrets.

Setup, one time, by Anubhav:
1. Create a public GitHub repo, for example anubhavjindal/aasmaan-live-data.
2. Push the contents of this folder to it.
3. Cloudflare dashboard, My Profile, API Tokens, Create Token.
   Permission: Account, Cloudflare Pages, Edit. Account: your account.
4. GitHub repo, Settings, Secrets and variables, Actions, New repository
   secrets: CLOUDFLARE_API_TOKEN (token from step 3) and
   CLOUDFLARE_ACCOUNT_ID (your Cloudflare account id, shown in the
   dashboard sidebar; Pages-only tokens cannot list accounts).
5. Actions tab, Aasmaan live snapshots, Run workflow. Verify
   https://aasmaan-data.pages.dev/index.json updated_at is fresh.
6. Only then disable the Jarvis aasmaan-live-snapshots cron.

Notes:
- The script checks the Worker heartbeat first and exits in seconds when
  nobody is using the app, so most runs are tiny.
- GitHub cron can start a few minutes late under load. Acceptable here,
  snapshots already tolerate 5 minute cadence.
- GitHub disables scheduled workflows in public repos after 60 days with
  no repository activity. Push any commit monthly, or accept the email
  warning and re-enable with one click.
- Rollback: re-enable the Jarvis cron. Same script, same output.
