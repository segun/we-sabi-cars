# WeSabiCars payments

To launch on the existing server, follow the [production deployment steps](../deploy/BACHS.md).

## Sandbox catalogue

On 15 December 2026, all five products were active in the [Bachs sandbox](https://app.bachs.io/acct_68jIbyuZLKSlBaL2/test/products). Each is a one-time purchase. The USD price is the full amount payable by the customer in USD. WeSabiCars absorbs Bachs processing fees. Search plans are prepaid and do not renew automatically. Use separate IDs for production.

| Product | App plan or purchase | USD total | Sandbox product ID | Access |
| --- | --- | ---: | --- | --- |
| T1W | `tier1_weekly` | $5.00 | `prod_040cf5eddba9445f9914` | 5 searches per day for 7 days |
| T1M | `tier1_monthly` | $15.00 | `prod_5dbfe5ada1894ca69877` | 5 searches per day for one calendar month |
| T2M | `tier2_monthly` | $30.00 | `prod_33e0dcc63efd4ea385ad` | 10 searches per day for one calendar month, including scheduled searches |
| T3M | `tier3_monthly` | $100.00 | `prod_62ef665ab7f94ee4aba0` | Unlimited searches for one calendar month with fair use, including scheduled searches |
| VIN check | One standalone check | $1.50 | `prod_aa3e285b29fb4a6f9b3b` | One VIN check on any plan, including Free |

## Fees and local currencies

- In [checkout settings](https://app.bachs.io/acct_68jIbyuZLKSlBaL2/test/settings?tab=payments), use **I pay fees** and enable **Adaptive pricing**. Both were already set in the sandbox. Verify these settings separately in production.
- Use each full product price at checkout. Bachs deducts its fee from the proceeds. For example, at the [standard USD card rate](https://docs.bachs.io/for-you/fees) of 5% plus $0.40, a $5.00 sale leaves $4.35 before any additional charges. Track the fee separately from the gross order amount.
- All five fixed NGN prices were removed. Let [adaptive pricing](https://docs.bachs.io/guides/products/local-pricing) calculate the buyer's local amount. Leave `billing_currency` unset to allow the hosted currency picker. [Forcing NGN](https://docs.bachs.io/guides/checkout/any-currency-checkout) on a USD-only product returned `BILLING_CURRENCY_NOT_AVAILABLE` in sandbox.
- When confirming a payment, compare the retrieved checkout's base amount and currency with the order. Record the buyer's payment currency separately. A converted local payment can differ from the USD amount, and the net settlement also reflects fees.

## Local sandbox checkout

With Docker Compose, use the local MySQL database and a sandbox key in the ignored `.env` file. Keep the public port bound to loopback. Set these values alongside the existing `BACHS_API_KEY`.

```dotenv
WEBSITE_PUBLIC_URL=http://localhost:8000
BACHS_ENVIRONMENT=sandbox
BACHS_LOCAL_TEST_EVENTS=true
BACHS_WEBHOOK_SECRET=
```

Run `docker compose up -d --build --no-deps website` if the local database is already running. Open [local plans](http://localhost:8000/chat#plans), choose the VIN check and use the **Test cards** panel on the [Bachs sandbox checkout](https://docs.bachs.io/integrate/sandbox). After payment, the overlay closes and the chat displays **Payment confirmed** once the server verifies the order. Check **Recent orders and balance** or send `/profile`. The test purchase grants access in this database. It does not place a VIN report request.

The website checks open sandbox sessions with Bachs about every five seconds. It signs simulated events with a temporary key held in memory. The handler verifies the signature and checks the paid session with Bachs again before granting access. Simulated event IDs start with `local_sandbox_`. The website checks recently expired orders less frequently for up to one hour. This tests the purchase flow independently of provider webhook delivery.

This option only works with a loopback website origin, a sandbox key, sandbox mode and no configured signing secret. A configured secret selects genuine webhook delivery. To test actual signed events, use [CLI forwarding](#configuration) with the forwarding session's secret. Production always requires the registered destination's signing secret.

## Configuration

1. Set `WEBSITE_PUBLIC_URL` to the website origin. Use a separate test database for the sandbox. The bot, website and admin each read the same database within an environment. A paid sandbox order grants real app access in that database.
2. Use a server-side Bachs API key with `payments:write` for creating and retrieving checkout sessions. Keep the key and webhook secret out of the browser, screenshots and source control.
3. In the [Bachs Developer Portal](https://docs.bachs.io/guides/webhooks/overview), register an HTTPS endpoint at the website origin plus `/api/bachs/webhook`. For the current public domain the endpoint is `https://nextline.chat/api/bachs/webhook`. Select `checkout.completed`, `collection.succeeded`, `collection.failed` and `checkout.expired`. Use that destination's signing secret. Preserve the raw POST body and `X-Bachs-Signature-V2` header at the reverse proxy.
4. For hosted checkout with provider webhooks, set `BACHS_ENVIRONMENT` to `sandbox` or `production`, `BACHS_API_KEY` to the matching key and `BACHS_WEBHOOK_SECRET` to the signing secret. Missing credentials or `BACHS_ENVIRONMENT=disabled` leave hosted deployments closed. Use `GOODCAR_API_KEY` or a complete VinAudit configuration to enable VIN sales.
5. In production, create five separate one-time products, verify their prices and fee settings, and supply the live IDs through `BACHS_PRODUCT_TIER1_WEEKLY`, `BACHS_PRODUCT_TIER1_MONTHLY`, `BACHS_PRODUCT_TIER2_MONTHLY`, `BACHS_PRODUCT_TIER3_MONTHLY` and `BACHS_PRODUCT_VIN_CHECK`. A live key cannot use the sandbox defaults.
6. Install the locked dependencies, initialize the schema, and restart the website, admin and bot together. Check the website and Bachs delivery log with a sandbox order before enabling production. Reconcile any outstanding payments from retired methods separately. Historical records remain in the database.

For a local test, set `WEBSITE_PUBLIC_URL=http://localhost:8000`. Use the [Bachs CLI](https://docs.bachs.io/developer-portal/local-testing) with a sandbox credential authorized for local forwarding. The CLI required `webhooks:write` during testing. The application does not need that scope to receive signed webhooks. Use the temporary signing secret emitted by the listener for this session only.

```sh
bachs listen --forward-to localhost:8000/api/bachs/webhook --events checkout.completed,collection.succeeded,collection.failed,checkout.expired
```

[Bachs redirect URLs](https://docs.bachs.io/guides/checkout/checkout-sessions) must be public, even in sandbox. On localhost, the website opens the [Bachs sandbox overlay](https://docs.bachs.io/guides/checkout/overlay-checkout) above the chat and checks the signed-in customer's order every three seconds. If the overlay script is unavailable, open checkout in a new tab and keep the chat tab open for confirmation. Closing an unpaid overlay lets you resume the same order. You can also reopen **Recent orders and balance** under `/pay`. Local CLI forwarding does not retry failed deliveries.

On a public host, Bachs redirects to `/chat#order=<reference>` on success or `/chat#cancel=<reference>` on cancellation. The website uses its own order reference for the status check. Only the server can grant access.

## Order lifecycle

- Telegram sends a personal website sign-in link. The link expires in 10 minutes and can be used once. Prices, checkout buttons, order status and payment support details are on the website.
- The verified website session and CSRF token authorize both checkout steps. `POST /api/checkout/quote` takes a catalogue code. `POST /api/checkout` takes the returned order reference. The server fixes the product, quantity, upgrade amount and customer. Quotes last up to ten minutes. Sessions last up to 30 minutes. The app omits local billing overrides.
- The backend saves a unique order reference and idempotency key before the provider write. Repeated clicks reuse the same order. A failed read after a successful create can be retried without another create. For an uncertain write, check Bachs request logs by reference before any recovery. A matching signed event can reconcile a lost creation response. Never issue a second payment to resolve an unknown outcome.
- The [signed webhook](https://docs.bachs.io/build/use-cases/digital-products) triggers a fresh checkout retrieval. Both a completed checkout and successful payment status are required. The checkout ID, reference, base amount and currency must match. The first success event records the purchase and grants access atomically. Duplicate or stale notifications cannot grant again. A failed attempt is retryable. An expired checkout may still complete. Failure during processing rolls back the transaction so registered endpoints can redeliver.
- `GET /api/orders` and `GET /api/orders/{reference}` show only the signed-in customer's orders. A redirect never grants access. Customers can close the page while confirmation is pending.
- Renewals and lower-tier purchases start after prepaid access. The [one-off upgrade price](https://docs.bachs.io/guides/checkout/adhoc-pricing) covers the difference for the remaining time in eligible periods. If a paid upgrade conflicts with a changed subscription, the order is flagged for reconciliation in **Payments**. Check it in Bachs before adjusting the account. Refunds and disputes require separate reconciliation.
- A VIN purchase grants one non-expiring report credit usable by either linked identity, including Free. Only finite allowances previously paid for are retained through upgrades and used first. A legacy unlimited VIN setting contributes zero credits. Unlimited searches never grant unlimited reports. A failed or undelivered report releases its reservation.

## Automatic fair use for T3M

- Share usage across linked website and Telegram accounts. The first 30 searches each day run normally. Above 30, monitor frequency while keeping access open. There is no hard daily cap.
- Warn after more than 10 manual searches within 5 minutes. Exclude legitimate scheduled runs and system retries from burst detection.
- If bursts continue after the warning, pause manual searches for 15 minutes. The second incident within 24 hours triggers 30 minutes, then 60 minutes for each subsequent incident. Restore access automatically and reset restrictions after 24 hours without an incident.
- Tell the customer when access resumes. Keep support and VIN checks available. Log incidents for admin visibility without requiring review or permanent account blocks. Show the fair-use terms before purchase.

## Sandbox checks on 15 December 2026

All five hosted USD checkout totals matched the catalogue. The application also created a prorated $4.84 upgrade from T1M to T2M with ten days remaining in a 31-day period. The GBP card form returned a temporary provider error. Switching to USD worked.

A test Telegram handoff opened the website. Bachs confirmed a simulated $5.00 USD T1W card payment with a $0.65 fee. The retrieved checkout returned `status=completed` and `payment_status=succeeded`. Locally signed test deliveries for both success event types retrieved that completed sandbox checkout and activated one shared period with no duplicate renewal. Two isolated BNB (BEP-20) sandbox purchases returned to chat automatically. The $1.50 purchase granted one shared VIN credit. The $100 T3M purchase activated Tier 3 and left that credit intact. Direct provider-to-server delivery was not tested. The sandbox key lacked the local forwarding scope. Production checkout, live settlement and refunds remain untested.
