# Car Finder

WeSabiCars searches for cars through an OpenAI Agents SDK agent. Customers can use the Telegram bot or the website chat to describe a car and refine the search in the same conversation. The assistant asks for missing details, searches the web, and returns up to five sourced listings when it finds matching cars. Each listing still needs checking with the seller for its current price, condition and availability.

## Plans

| Plan | NGN | USD | Stars | Access |
| --- | --- | --- | --- | --- |
| Free | Free | Free | Free | 1 search result per day and no VIN checks. |
| Tier 1 weekly | ₦25,000/week | $20/week | 1,000/week | 5 search results per day and 7 VIN checks per payment. |
| Tier 1 monthly | ₦75,000/month | $60/month | 3,000/month | 5 search results per day and 30 VIN checks per payment. |
| Tier 2 monthly | ₦250,000/month | $200/month | 10,000/month | 10 search results per day and 150 VIN checks per payment, plus daily scheduled searches. |
| Tier 3 monthly | ₦750,000/month | $600/month | 30,000/month | Unlimited search results and VIN checks, plus scheduled searches and available listing photos. |

One search result is one delivered set of one to five distinct listings. If the agent cannot verify any matches, it explains this and the customer's daily search allowance is not used. Search allowances reset at midnight in `CAR_FINDER_TIMEZONE` (Africa/Lagos by default). VIN checks can be used at any time during the paid period. A same-plan renewal paid in advance starts only after the existing paid subscription ends, and its new VIN allowance becomes available then. Unused VIN checks expire at the end of each period and never carry over. An empty, failed or undelivered search or VIN report does not consume its allowance. Scheduled search results count towards the same daily search limit. Existing subscription records are used to determine the current VIN period; for older imported accounts without matching payment history, its start is inferred from the plan expiry. A weekly grant lasts seven days; a monthly grant lasts one calendar month.

Telegram `/pay` opens bank-transfer options in website chat; `/stars` remains available in Telegram when the administrator selects Telegram Stars in Payment settings. Bank payments require the administrator to verify the transfer and activate the plan. Stars payments activate automatically after Telegram confirms payment; the customer must accept the purchase terms first. Payments do not renew automatically. A same-plan purchase extends any remaining access; changing plans takes effect immediately and replaces the remaining time on the old plan. Customers can contact the operator with `/paysupport`.

Registration asks for a full name and email. The name is optional; both channels require email verification with a six-digit code before chat can continue. Existing Telegram customers are prompted to verify their saved email; customers who previously skipped it are asked to enter one first. An initial message or greeting such as “Hi” is not saved as the name; the bot asks for the name first. When a name is supplied, the bot addresses the user by it. Existing names can be corrected using `/editprofile` or in the admin customer profile. A local scope check rejects obvious non-car messages before an AI request; because this is a keyword-based check, unusual vehicle names or ambiguous follow-ups may need to be rephrased.

## Telegram commands

- `/start` — register or open the bot.
- `/locations` — list saved search locations. Add one with `/locations add Lagos, Nigeria`; set a saved location by number or name with `/locations default 1` or `/locations default Lagos, Nigeria` (the name can also be a new location). Clear the default with `/locations default off`, or remove a saved location with `/locations remove 1`.
- `/sites` — list saved websites. Add sites with `/sites add cars.com, cargurus.com`; choose defaults with `/sites default 1,2` or `/sites default cars.com, cargurus.com`; select every saved site with `/sites default all`; or clear defaults with `/sites default off`. Remove one or more with `/sites remove 1,2`, `/sites remove cars.com, cargurus.com`, or `/sites remove all`. Numbers are taken from the current `/sites` list. Selecting all also includes sites saved later; selecting specific sites leaves other saved sites available without making them defaults.
- `/profile` — see account, plan, daily allowance and Telegram user ID.
- `/editprofile` — update name and email.
- `/plans` — see the plans and prices.
- `/vin VIN` — request a vehicle history report within the plan's VIN allowance, for example `/vin 1VXBR12EXCP901214`.
- `/pay` — open the website payment options using a personal sign-in link.
- `/stars` — choose a Telegram Stars plan when enabled, for example `/stars tier2_monthly`.
- `/terms` and `/agree_terms` — read and accept the purchase terms before the first Stars purchase.
- `/paysupport` — get payment support instructions and payment options. Add a message to contact the operator, for example `/paysupport Please check my transfer`.
- `/paid REFERENCE AMOUNT` — report a bank transfer using its reference and the amount sent.
- `/admin your message` — send a message to the administrator, for example `/admin I need help with my payment`. The admin can reply directly in the customer's chat.
- `/new` or `/clear` — clear the current chat's search conversation.
- Say “Send me this search every day at 7am”, or “Find a 2021 GLE 450 in Lagos under ₦90m every day at 7am” — create a daily search (Tier 2/3).
- `/schedule 07:00 | Find a 2021 GLE 450 in Lagos under ₦90m` — the existing command also works.
- `/schedules` and `/unschedule ID` — list and remove daily searches. For example, `/unschedule abc123def456` removes the search with that ID; use the ID shown by `/schedules`.
- `/help` — show usage instructions.

The same location and site commands work in website chat. Every listing search requires a car make, model and search location; budget and other details are optional. A customer can include multiple website domains in the request or enter them as a comma-separated list when asked. Telegram and website accounts linked through the same verified email share saved locations, sites and defaults; their active conversations remain separate. When previously separate lists are first combined, all saved entries are kept. If both channels had a default, the Telegram default takes precedence. Any sites from the other list remain saved without silently widening the chosen default sites. If only one channel had a default, that default is kept. The bot offers to set newly saved locations or sites as defaults; without a default, it asks the customer to choose a saved location or enter a new one, and whether to use saved sites. Saying no to preferred sites searches across suitable marketplaces. `/new` clears the current search, not saved preferences. Preference changes apply to new searches; use `/new` to start a new chat search. Interpreting a new location entered in a command uses the search interpreter without a web search and records its token usage; selecting a saved location or managing sites does not call the model.

The bot can reuse the current search and will ask for missing car details or an ambiguous time. It displays the saved criteria, time and time zone. Times use `CAR_FINDER_TIMEZONE` by default; a named time zone can be requested in the message. Send `/cancel` while answering scheduling questions to discard the setup. Currently schedules run once daily at a chosen time; weekday-only, weekly and delayed-start schedules are not supported. Missed days aren't replayed. Schedules pause when a qualifying plan expires. A scheduled search must have a make and model, and either a location in its criteria or a saved default location; it cannot pause for an interactive answer. If its criteria do not specify sites, it uses saved sites when those are the default, or otherwise searches across suitable sites. Photos are included only when the search tool supplies an image linked to the exact sourced listing; unavailable photos are reported rather than substituted.

Scheduled searches seek listings that have not previously been delivered to that customer, including listings from manual searches and from their verified, linked website or Telegram account. URL tracking parameters are ignored, and the VIN is also checked when it is available. The bot records a listing only after delivery. It sends up to five new listings; if it cannot verify any, it sends a status message, does not use the search allowance, and tries again at the next scheduled time. Website results appear in website chat; Telegram results arrive in Telegram. The delivery history starts when this feature is deployed: older Telegram replies were not stored as structured listing records. A relisted car with a different URL and no VIN cannot always be recognised as the same vehicle.

Each listing shows a VIN when one is found for that specific vehicle; otherwise ask the seller. Verify the VIN with the seller before checking. History checks run only when a customer requests `/vin` and the provider is configured; they use the separate VIN allowance. This integration covers U.S. vehicle history records, not Nigerian registration or theft records. Reports vary with the provider's available data and are not proof that a vehicle has a clean history. The bot shows the report date when supplied; obtain an independent inspection as well.

## Configure VIN history checks

The bot supports GoodCar's Vehicle History API. Add the key from the [GoodCar business dashboard](https://business.goodcar.com/members/dashboard) to `.env`:

```dotenv
GOODCAR_API_KEY=your-goodcar-api-key
```

Restart the bot after changing `.env` (`docker compose up -d --build app` with Compose). Without a configured provider, customers are told that VIN checks are being set up. The bot posts the VIN to GoodCar's comprehensive report API; the bearer key stays on the server. A live GoodCar API response has been verified. The bot sends a concise history summary and a link to the full report when available; Telegram delivery still needs a live check after deployment.

History reports can consume GoodCar credits or incur charges independently of customers' subscriptions, including when an ambiguous provider error occurs. The bot records each Telegram request before contacting GoodCar so automatic retries and restarts do not order the same request twice. A separate `/vin` command is a new request and may use another credit. If a request is interrupted before a response is stored, the bot does not automatically repeat it; check the provider account before retrying.

The existing VinAudit integration remains available as a fallback when `GOODCAR_API_KEY` is blank. To enable it, set `VINAUDIT_API_KEY`, `VINAUDIT_USERNAME`, and `VINAUDIT_PASSWORD`; optionally set `VINAUDIT_TEST_MODE=true` for provider test VINs. For VinAudit, `VIN_REPORT_REUSE_DAYS` controls report-ID reuse from 1 to 89 days (default 30).

## Start with Docker Compose

Set `TELEGRAM_BOT_TOKEN`, `OPENAI_API_KEY`, `MYSQL_PASSWORD`, `MYSQL_ROOT_PASSWORD`, `ADMIN_USERNAME`, `ADMIN_PASSWORD` and the Cloudflare email settings below in `.env`. The admin password must be at least 12 characters. If you have an existing SQLite database, follow [the one-time migration steps](#move-existing-sqlite-data-to-mysql) before starting the full stack for the first time.

Start Docker Desktop, stop any separately running instance of the Telegram bot, and run:

```bash
docker compose up -d --build
```

This starts the Telegram bot and shared chat worker, the public website, the admin website, MySQL and Redis. Open `http://127.0.0.1:8000` for WeSabiCars and `http://127.0.0.1:8080` for the admin website. Set `WEBSITE_PUBLISHED_PORT` or `ADMIN_PUBLISHED_PORT` to choose different host ports. View application logs with `docker compose logs -f app website admin`.

The services use `restart: unless-stopped`, so Docker restarts them after a crash or Docker restart unless you deliberately stop them. On macOS, enable Docker Desktop's **Start Docker Desktop when you sign in** setting if you want them to come back automatically after login. MySQL and Redis data persist in Docker volumes; the databases are not published to the host. Redis is included for future distributed work and is not required by the current bot.

If admin credentials are missing, the admin service fails closed until they are configured; the bot remains separate. Telegram permits only one active poller per token, so do not run the Compose bot alongside a separate local bot.

## Run without Docker

For production on `drawback-web01` without `uv`, use the [server deployment and migration guide](deploy/README.md). The commands below describe local development.

Requirements: Python 3.12 or later, [uv](https://docs.astral.sh/uv/), a Telegram bot token and an OpenAI API key with access to the configured model and web search.

Set `TELEGRAM_BOT_TOKEN` and `OPENAI_API_KEY` in `.env`, then:

```bash
uv sync
uv run car-finder
```

The default local database is `var/car-finder.sqlite3`. The app must remain running. `TELEGRAM_ALLOWED_USER_IDS` can restrict access to a comma-separated list of numeric Telegram IDs; leave it empty to allow anyone who can message the bot. The bot only handles private text messages.

### Agent models

The worker chooses a model independently for each role. With no model settings present, the defaults are:

| Role | Environment setting | Default |
| --- | --- | --- |
| Criteria interpreter | `OPENAI_CRITERIA_MODEL` | `gpt-6-luna` |
| Conversation | `OPENAI_CONVERSATION_MODEL` | `gpt-6-luna` |
| Search | `OPENAI_SEARCH_MODEL` | `gpt-6.1-terra` |
| Search for plans with photos | `OPENAI_PHOTO_SEARCH_MODEL` | `gpt-6.1-terra` |
| Listing location verification | `OPENAI_LOCATION_MODEL` | `gpt-6.1-terra` |
| Schedule interpretation | `OPENAI_SCHEDULE_MODEL` | `gpt-6-luna` |

In the admin website, open **Agent models** and choose a model for each role. Saving applies the changes to new Telegram, website and scheduled requests without a restart; a request already in progress keeps its original choices. The choices are stored in the shared database and take precedence over environment settings. The dropdown includes Luna, Terra, Sol and Astra with their standard input/output prices. The API key must have access to the selected models.

Alternatively, set any role's environment value as an initial default and restart the bot and admin to apply it where no administrator choice has been saved. Models must support structured outputs; search and location models must support the Responses API web search tool. For plans with photos, the application extracts image links from verified listing pages without sending images to the model. Some sites may block automated access or prevent image embedding.

The old example configuration set `OPENAI_MODEL=gpt-6.2-astra` globally. On upgrade, that particular legacy value gives way to the lower-cost defaults above. To keep Astra for a role, select it in the admin page or set that role's environment variable explicitly. Other legacy `OPENAI_MODEL` values remain a fallback for roles without an environment override or saved admin choice. Copying the code does not update the protected server environment file. Review listing quality, location checks and scheduling accuracy after changing models.

OpenAI can automatically cache eligible prompt prefixes; the app does not explicitly set a cache policy or guarantee cache hits. The dashboard reports cached input and cache-write tokens when the provider returns them. On GPT-6.2, the SDK currently sends the agent instructions in the top-level `instructions` field; OpenAI documents that these instructions are not an eligible reusable prefix there, so cache savings on those instructions should not be assumed. Search-content tokens and web-search tool calls are billed separately from model output.

Start the website in another terminal with `uv run car-finder-website`. It uses the same database and the bot's durable worker to process browser messages, so keep both processes running. The website is at `http://127.0.0.1:8000`.

### Advertising attribution

The admin **Ad tracking** page creates tagged campaign links and reports tagged
visits, verified new customers, customers receiving their first listing, new
paying customers, and confirmed payment revenue. It breaks results down by
source, campaign and creative version. Enter daily ad spend, impressions and
clicks from each ad platform on that page; these figures are not imported
automatically. Spending and revenue stay in their original currencies and the
displayed ROAS is gross revenue divided by ad spend, not profit. The selected
date range selects the dates of the credited ad visits and includes subsequent
conversions attributed to those visits. Unattributed outcomes use their event
dates. Recent cohorts may still be collecting conversions.

Campaign tags use `utm_source`, `utm_medium`, `utm_campaign` and `utm_content`.
The website retains an opaque visit token for seven days and passes it to the
Telegram bot when a visitor chooses the Telegram link. Verified linked website
and Telegram accounts share campaign attribution. Each conversion is credited
to the most recent linked tagged visit in the preceding seven days. A first
search is counted only after at least one listing is delivered; a bank payment
counts only after administrator verification, and Telegram Stars count only
after confirmation. Refunds are removed from first-party revenue. Users who
block the tracking script, switch devices before linking accounts, or convert
outside the attribution window may remain unattributed.

Optional server-side ad conversion connections are configured with these pairs
in the shared server environment: `META_PIXEL_ID` and
`META_CONVERSIONS_ACCESS_TOKEN`, `TIKTOK_PIXEL_ID` and
`TIKTOK_EVENTS_ACCESS_TOKEN`, and `SNAP_PIXEL_ID` and
`SNAP_CONVERSIONS_ACCESS_TOKEN`. Keep the access tokens secret. Leave any pair
empty to leave that connection disabled. The bot worker queues verified website
registrations, first delivered searches and confirmed website payments for the
matching platform, retries temporary failures with a stable event ID, and
expires events after seven days. The admin page shows connection and queue
status. Telegram conversions are included in first-party reporting but are not
sent to the platforms as website events. This server-side connection does not
install a browser pixel or import platform statistics. Matching uses the ad
click ID when supplied, the visitor's IP address and browser user agent; it does
not send email addresses, VINs or chat messages. The bot clears click IDs, IP
addresses and user agents after 15 days while retaining campaign totals.
Platform credentials and a
live Events Manager test are still needed before claiming platform attribution
is working.

### Website chat

Website visitors enter an email and a code sent to it; the same flow signs in an existing user or creates an account. A name is optional and there is no website password to remember. Browser sessions use an HttpOnly cookie. A Telegram customer who verifies the same email on both channels shares their subscription and daily allowances on the website. Search history, usage attribution and support messages retain their original channel. Existing Telegram email addresses are not trusted for linking until verified. If both channel accounts already have active paid plans, automatic linking is paused and the customer is asked to contact the administrator so neither plan is discarded.

Telegram `/pay` sends a personal link for the verified customer. Opening it signs the customer into their linked website account and places `/pay` in the website chat, where the plan commands can be clicked. The link expires after ten minutes and can be used once; the customer can request another with `/pay`. It is a sign-in credential and should not be shared. The token is in the URL fragment, and the handoff table stores only its hash; the bot temporarily retains the outgoing link in its delivery queue until it is sent. If the browser is signed in to another account, the customer can sign out or use a private window. Website bank requests can still be reported from either linked chat. Set `WEBSITE_PUBLIC_URL` to the public HTTPS origin (default `https://nextline.chat`); for local testing only, `http://localhost:8000` is allowed.

The same payment link is offered with `/paysupport`, when a customer has exhausted their daily search allowance or VIN allowance, and when their plan does not include scheduled searches. In website chat, a clickable `/pay` command opens the options in the current session. Renewing or switching to a plan with the same daily search limit does not reset search usage already counted today. Same-plan renewals keep the current VIN balance until that period ends; a different plan takes effect immediately.

The website uses bank transfer for paid plans, including when Telegram Stars are selected for Telegram. Scheduled website results appear in the customer's website chat when they return. The existing bot service runs the scheduler and shared worker, so it must remain running for website searches and scheduled results. Set `WEBSITE_COOKIE_SECURE=true` when serving the website through HTTPS. Compose binds the website to localhost; expose it through a properly configured HTTPS reverse proxy for public access while keeping MySQL, Redis and the admin private.

### Cloudflare verification email

1. Use Cloudflare DNS for `nextline.chat` and onboard the domain in **Email Service → Email Sending**. Cloudflare provisions the required sending DNS records.
2. Create a Cloudflare API token with **Email Sending: Edit** permission for that account. Set `MAIL_FROM=support@nextline.chat`, `MAIL_SUPPORT=support@nextline.chat`, `CLOUDFLARE_EMAIL_API_TOKEN` and `CLOUDFLARE_R2_ACCOUNT_ID` in `.env`. The account ID must belong to the Cloudflare account on which the sending domain is onboarded. `CLOUDFLARE_EMAIL_ACCOUNT_ID` may be used instead of the R2-named variable.
3. Optionally set `OTP_SECRET` to a dedicated random secret of at least 32 characters; generate one with `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`. If it is blank, the Cloudflare email token protects the stored code hashes. All app and website instances must use the same secret. Restart both services after changing these settings.

Codes expire after 10 minutes, are single-use, and allow five attempts. Verification fails closed when Cloudflare settings are missing or sending fails. No real email is sent by the automated tests.

### Contact and feedback

The public `/contact` page is linked from the landing page and website chat, including the sign-in screen. Customers can send their email address and feedback without signing in. If they are signed in, their email is prefilled and can be changed. The website sends the message through the same Cloudflare Email Sending account, from `MAIL_FROM` to `MAIL_SUPPORT` (default `support@nextline.chat`), with the customer's email as the reply-to address. The sender receives a success message only after Cloudflare accepts or queues the email; a failed submission remains on the form so it can be retried. A functioning support mailbox or email-routing destination is required to receive the message. The endpoint applies rate limits and does not log customer messages. No real email is sent by the automated tests.

### Admin website

Add a username and a strong unique password of at least 12 characters to `.env`:

```dotenv
ADMIN_USERNAME=your-admin-username
ADMIN_PASSWORD=replace-with-a-long-unique-password
```

When running without Docker, start the admin website against the same database as the bot in a separate terminal:

```bash
uv run car-finder-admin-web
```

Open `http://127.0.0.1:8080` and sign in. The dashboard shows all-time total and per-customer token usage, estimated API costs, payment reports and support messages. **Search usage** separates each customer's manual search conversation (a new one starts with `/new`), scheduled search executions by schedule and day, and schedule setup. It also shows model responses, tokens, web searches and estimated cost for each agent and model; that breakdown covers newly recorded usage. The customer profile also shows their individual breakdown. Usage recorded before search attribution was added is retained as earlier usage; old scheduled runs can be identified, but earlier manual search boundaries cannot be reconstructed reliably. From a customer profile you can correct the name, grant a plan, block/unblock the account, and send an unrestricted text message to their chat. Blocking pauses their searches, including scheduled ones; they can still contact you with `/admin`.

In **Application logs**, the bot is selected by default; select Website, Admin, or All applications to inspect other services. Filter by level, text, request ID, customer ID, and date/time, and expand an event to see its details. Search events share a request ID such as `telegram:123`; website chat requests processed by the bot use a `website:` request ID. Bot logs include search configuration, marketplace passes, listing and location verification results, VIN provider status, and delivery steps. The displayed time uses the browser's time zone.

The **system-wide log level** is stored in the shared application database and applies to the bot, website and admin within a few seconds without a restart. The initial level is INFO. Select DEBUG for more steps or TRACE for the most detail across all levels; WARNING, ERROR and CRITICAL record progressively fewer events. Changes affect future events, not earlier ones. Logs are retained for 30 days and older entries are removed automatically. The database-backed viewer collects application events after deployment; it does not import existing systemd or Docker logs. Passwords, API keys, cookies, verification codes, customer message bodies and full provider responses are not intentionally logged; URL query strings and email addresses are redacted. Logging uses a bounded background queue to avoid blocking customer requests; if the database is unavailable or the queue fills, entries can be lost and a warning is written to the service's standard error.

In **Payment settings**, select the active payment method and enter or review NGN and USD bank details and the USD prices. `PAYMENT_NGN_BANK` and `PAYMENT_USD_BANK` can supply initial account details once. The current plan prices initialize USD at ₦1,250 per dollar and Stars at ₦25 per Star; these are fixed pricing assumptions, not live exchange rates. The first startup with the current price schedule sets USD prices to $20, $60, $200 and $600; later admin edits are retained. When a plan's NGN price changes, its USD price is recalculated; custom USD prices for unchanged plans are retained. An older `PAYMENT_USD_NGN_RATE` setting is no longer used. NGN and Stars prices are configured in `src/car_finder/plans.py`. A bank-transfer currency cannot be used until its account and applicable price are configured. Switching methods preserves these settings and existing payment records.

Each bank-transfer request saves a unique narration, customer, plan, currency, quoted amount and account details. When a customer reports `/paid`, check the bank statement for the exact narration, currency and amount before using **Verify & activate**. The customer receives a message when their report is verified or rejected. Website payments for a linked Telegram account notify both chats. If delivery cannot be confirmed, the dashboard warns the admin; the payment decision still stands, and the admin can contact the customer from their profile. Existing bank requests remain reportable and reviewable after switching to Stars or changing prices. Switching to bank disables new Stars invoices and rejects checkout on unpaid Stars invoices; unpaid Stars invoices at older prices are also rejected. A Stars payment already approved before a switch or price change is still recorded and activated. Manual grants do not record payments.

The **Payments** view also shows confirmed Telegram charges and flags unexpected receipts and refunds for review. Telegram's transaction ID is retained to help reconcile payments or issue a refund through Telegram. Refund notifications flag the payment for review; they do not automatically alter plan access, since other payments or manual grants may have changed it. Review the customer's access and update it if needed before marking the issue reviewed.

The admin server binds to `127.0.0.1` by default and sessions expire after eight hours or a server restart. Keep it private; for remote access use an SSH tunnel or an authenticated HTTPS reverse proxy and set `ADMIN_COOKIE_SECURE=true` when using HTTPS. The login has an in-process attempt limit; production deployments exposed beyond localhost should add network-level access restrictions and persistent rate limiting.

## Move existing SQLite data to MySQL

The commands in this section are for a local Docker deployment. For `drawback-web01`, follow the [server deployment and migration guide](deploy/README.md), including its steps for a new Python virtual environment, MySQL and systemd.

Stop the old bot first. Before starting the new app against an empty MySQL database:

```bash
docker compose up -d mysql redis
docker compose run --build --rm -v "$PWD/var:/migration:ro" app \
  python -m car_finder.migrate --source /migration/car-finder.sqlite3
docker compose up -d --build
```

The migration copies the inbox, polling checkpoint, conversation history, accounts, subscriptions, website identities and verified emails, usage, schedules, payments, support messages, block records and VIN request history when present. It refuses a non-empty target and leaves the SQLite source unchanged. Older customers without a verified email will be asked to verify one before continuing.

## Operator commands

Show measured token and web-search usage and estimated OpenAI costs:

```bash
docker compose exec app car-finder-admin report --days 30
```

Costs are estimates, priced per agent for `gpt-6.2-astra`, `gpt-6.2-sol`, `gpt-6.1-terra` and `gpt-6-luna` at the standard rates recorded on 23 November 2026. Unknown models, missing usage and uncertain tool charges make the affected run unpriced. Estimates assume 30-minute cache writes and standard processing. Web-search calls, cached tokens and cache writes are tracked where reported. Estimates exclude hosting, payment fees and any provider charges not visible in the response; reconcile them with provider billing. The agent-level table shows known component costs separately; the overall total excludes a whole run if any component is unpriced.

Manually grant a plan to a registered user (their Telegram ID is shown by `/profile`):

```bash
docker compose exec app car-finder-admin grant 123456789 tier2_monthly
```

Replace the ID and plan with the real values. Available plan codes are `free`, `tier1_weekly`, `tier1_monthly`, `tier2_monthly` and `tier3_monthly`. This grants access and records an administrative change; it does not charge the user. `--days N` overrides the duration.

## Architecture and data

The agent uses OpenAI's hosted web-search tool. The app retains only listing URLs cited or encountered by that tool; consulted links without inline citations are flagged for verification. The Telegram inbox and prepared replies are durable, and different conversations can run concurrently. Telegram delivery is at least once: an interruption after Telegram accepts a message may occasionally produce a duplicate.

`DATABASE_URL` or `MYSQL_HOST` selects MySQL; otherwise local SQLite is used. Keep `.env` and database backups private. Completed inbox payloads are removed, while conversations persist until `/new` or `/clear`. Queries are sent to OpenAI and replies to Telegram. Agent tracing is disabled.

The earlier command-line proof of concept is in `backup/poc/`.

## Tests

```bash
uv run python -m unittest discover -s tests -v
```

Tests use simulated Telegram and OpenAI responses. A separate live deployment test is still required for MySQL, Docker, Telegram, web search and photos.

# Telegram
Done! Congratulations on your new bot. You will find it at t.me/WeSabiCarsBot. You can now add a description, about section and profile picture for your bot, see /help for a list of commands. By the way, when you've finished creating your cool bot, ping our Bot Support if you want a better username for it. Just make sure the bot is fully operational before you do this.

Use this token to access the HTTP API:

Keep your token secure and store it safely, it can be used by anyone to control your bot.

For a description of the Bot API, see this page: https://core.telegram.org/bots/api
