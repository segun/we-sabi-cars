# Enable Bachs on the existing Nextline server

This is an update for `drawback-web01`, with the website at `https://nextline.chat`, the current MySQL database and the existing systemd services. Allow a short maintenance window. Stop at any failed check. For a new server, follow the [installation guide](README.md) first.

## 1. Prepare the live Bachs account

1. Open the [Bachs dashboard](https://app.bachs.io/) and select **Live**. In **Settings → Verifications**, check that the payment methods you intend to offer are **Active**. Bachs approves capabilities individually. See [verification](https://docs.bachs.io/go-live).
2. In **Products**, create or locate these five active **one-time, fixed-price USD** products. Copy each live product ID into the matching setting in step 6. The app manages access periods. Leave recurring billing off. [Sandbox objects are separate](https://docs.bachs.io/integrate/sandbox).

| Product | USD total | Server setting |
| --- | ---: | --- |
| T1W | $5.00 | `BACHS_PRODUCT_TIER1_WEEKLY` |
| T1M | $15.00 | `BACHS_PRODUCT_TIER1_MONTHLY` |
| T2M | $30.00 | `BACHS_PRODUCT_TIER2_MONTHLY` |
| T3M | $100.00 | `BACHS_PRODUCT_TIER3_MONTHLY` |
| VIN check | $1.50 | `BACHS_PRODUCT_VIN_CHECK` |

3. In checkout settings, choose **I pay fees** and turn on [Adaptive Pricing](https://docs.bachs.io/guides/products/local-pricing). Leave fixed NGN prices empty. Use the full USD totals in the table.
4. In **Developer Portal → API keys**, create a live server key for Nextline with **`payments:write`**. This [includes read access](https://docs.bachs.io/api-reference/permissions). Manage products and webhook destinations in the dashboard. Save the [one-time key](https://docs.bachs.io/authentication) privately. Keep all secrets out of chat, source control, screenshots and command arguments.
5. Test a [sandbox webhook delivery](https://docs.bachs.io/integrate/sandbox) using a separate test website and database or [local forwarding](../docs/bachs.md#configuration). Use the test endpoint's own signing secret. Confirm one completed purchase grants access once. Sandbox purchases can grant real access if pointed at the production database.

## 2. Check the target and preview the upload

On the **Mac**, open two terminals. Keep terminal A local and connect to the server from terminal B.

**A · Mac**

```bash
cd /Users/aardvocate/src/car-finder
./copy-code.sh --dry-run
```

Check the destination is `drawback-web01:/opt/nextline/app/`. Review every deletion and unrelated change. The script syncs the working files on disk, including uncommitted source. It removes obsolete managed files and leaves the server environment and database alone.

**B · Server**

```bash
ssh drawback-web01
```

After you see the remote shell prompt, run the checks below.

```bash
hostname
sudo systemctl is-active nextline-website nextline-admin nextline-bot
/opt/nextline/venv/bin/python --version
curl -fsS https://nextline.chat/api/plans
```

Expect three active services and Python 3.12 or later. Confirm the site and server match the [deployment layout](README.md). Keep the existing MySQL settings, Telegram token, email credentials, model choices and VIN provider configuration. Resolve or record outstanding bank transfers and Stars payments before the old review screen goes away.

## 3. Back up, then close the old checkout

**B · Server** — keep this shell open and save the backup path. The protected directory will contain secrets.

```bash
sudo install -d -m 0700 /var/backups/nextline &&
backup=$(sudo mktemp -d /var/backups/nextline/pre-bachs.XXXXXXXX) &&
printf 'Backup directory %s\n' "$backup" &&
sudo cp -a /opt/nextline/app /opt/nextline/venv /etc/nextline/nextline.env "$backup/" &&
sudo systemctl stop nextline-website nextline-admin nextline-bot
```

Take a consistent backup or snapshot of the **existing production MySQL database** with your database backup tool. Record its restore point and verify it completed before continuing. The file copy above covers only the app, Python environment and settings. Skip all database provisioning and import steps.

```bash
sudoedit /etc/nextline/nextline.env
```

Update the following entries in place. Keep one line per key. Leave the other service settings intact.

```dotenv
WEBSITE_PUBLIC_URL=https://nextline.chat
WEBSITE_COOKIE_SECURE=true
BACHS_ENVIRONMENT=disabled
```

## 4. Install the release

**A · Mac**

```bash
./copy-code.sh
```

**B · Server** — use the existing virtual environment and the Bachs version tested in `uv.lock`.

```bash
sudo chmod 600 /etc/nextline/nextline.env
/opt/nextline/venv/bin/python -m pip install /opt/nextline/app 'bachs==2.1.0' &&
/opt/nextline/venv/bin/python -m pip check &&
/opt/nextline/venv/bin/python -c 'import car_finder.payments, car_finder.website' &&
sudo systemctl start nextline-schema
sudo journalctl -u nextline-schema -n 20 --no-pager
```

Continue only if the install, imports and schema succeeded. Look for `MySQL application schema is ready` in the latest run. The schema service is a one-shot task. These commands reuse the installed service definitions. If the unit paths or service account differ from the repository, compare those settings with [the deployment guide](README.md#6-install-the-service-definitions) before continuing.

```bash
sudo systemctl start nextline-bot nextline-website nextline-admin
sudo systemctl is-active nextline-bot nextline-website nextline-admin
curl -fsS http://127.0.0.1:8000/api/plans
curl -fsS http://127.0.0.1:8082/api/session
curl -fsS https://nextline.chat/api/plans
```

Expect three active services. Both plans responses should include `price_usd`, `"vin_price_usd": "1.50"`, `"vin_enabled": true` and `"checkout": null`. If VIN is unavailable, check the configured GoodCar or VinAudit credentials. If public prices differ from the local response, check the website proxy and caches. The public site uses port 8000. Admin uses 8082. Leave port 8080 alone.

## 5. Register the live webhook

In **Bachs Live → Developer Portal → Webhooks → Add destination**, use this exact HTTPS URL with no trailing slash.

```text
https://nextline.chat/api/bachs/webhook
```

Subscribe to `checkout.completed`, `collection.succeeded`, `collection.failed` and `checkout.expired`. Save the destination and copy its **signing secret** privately. This value is separate from the API key. Check that the destination is enabled. The [webhook endpoint](https://docs.bachs.io/guides/webhooks/overview) needs public POST access with the original request body and `X-Bachs-Signature-V2` header. Keep redirects, login prompts and browser challenges off this route.

## 6. Enable checkout

Enabling production opens checkout to signed-in customers. For a controlled first order, temporarily restrict just `/api/checkout/quote` and `/api/checkout` to the tester at your proxy. Keep `/api/bachs/webhook` and order status routes available.

**B · Server**

```bash
sudoedit /etc/nextline/nextline.env
```

Replace every placeholder below with its actual live value. Replace the existing disabled line. The key starts with `sk_live_`. All five `prod_` IDs must be distinct.

```dotenv
BACHS_ENVIRONMENT=production
BACHS_API_KEY=<live API key>
BACHS_WEBHOOK_SECRET=<live destination signing secret>
BACHS_PRODUCT_TIER1_WEEKLY=<T1W ID>
BACHS_PRODUCT_TIER1_MONTHLY=<T1M ID>
BACHS_PRODUCT_TIER2_MONTHLY=<T2M ID>
BACHS_PRODUCT_TIER3_MONTHLY=<T3M ID>
BACHS_PRODUCT_VIN_CHECK=<VIN ID>
```

Only the website needs to reload these Bachs settings.

```bash
sudo chmod 600 /etc/nextline/nextline.env
sudo systemctl restart nextline-website
sudo systemctl is-active nextline-website
curl -fsS https://nextline.chat/api/plans
curl -sS -i -H 'Content-Type: application/json' --data '{}' https://nextline.chat/api/bachs/webhook
```

Expect `"checkout": "production"`. The deliberately unsigned POST should return **HTTP 400** with `Invalid webhook.` This verifies routing and rejection of unsigned requests. A real signed delivery is still needed to verify the secret and automatic access.

## 7. Check the first payment

1. From a verified Free Telegram account, send `/pay`. Expect a personal website link. Check that it signs you in and opens the USD options. Telegram should show no invoice, price or bank details.
2. Select **VIN check** and confirm the hosted checkout total is **$1.50 USD**. Check the local currency picker if relevant. Leaving without paying must grant zero credits.
3. A live payment moves real money. Use an authorized genuine purchase or observe the first customer order. Never enter sandbox card numbers on live checkout.
4. In the Bachs delivery log, look for an HTTP 2xx on the success event. In [Admin → Payments](https://admin.nextline.chat), match its order reference, product, payment ID, currency, gross amount and fee. Expect `paid`. Confirm **Recent orders and balance** shows one additional credit and the linked Telegram `/profile` reflects it. For a plan purchase, verify the plan and expiry instead.
5. If you used a temporary tester restriction, remove it after the checks pass. Monitor subsequent orders and any `review` or `uncertain` entries.

## If a check fails

```bash
sudo journalctl -u nextline-website -u nextline-bot -u nextline-admin -n 80 --no-pager
```

- **Before any live checkout exists**, set `BACHS_ENVIRONMENT=disabled` and restart `nextline-website` to close checkout. If the app release itself fails, stop the three services, restore the backed-up app, virtual environment and configuration to their original paths, then restart the three services. The previous app can display the retired payment methods again. Check this before reopening to customers.
- **Once live sessions exist**, pause new orders at the proxy on the two checkout paths in step 6. Keep production mode and the webhook running. Disabling the integration also stops webhook processing and can leave customers waiting. A hosted checkout may still complete.
- **Paid in Bachs but pending here**, match the reference in both systems, check the live secret and delivery log, fix the cause and [resend the missed event](https://docs.bachs.io/guides/webhooks/overview). Verify one grant. Avoid a second payment, a duplicate manual grant or overwriting the live database with an older backup.
- **Conflicting upgrade or uncertain checkout**, reconcile the order with Bachs before retrying. See [order handling](../docs/bachs.md#order-lifecycle) for late events, upgrades, refunds and disputes.
