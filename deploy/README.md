# Move Nextline to drawback-web01 without Docker

This guide takes you from the code on your Mac to a running Nextline installation on `drawback-web01`. It uses Python's built-in virtual environment, `pip` and `systemd`; neither Docker nor the `uv` command is required on the server.

| Component | Location |
| --- | --- |
| Source code | `/opt/nextline/app` |
| Server Python environment | `/opt/nextline/venv` |
| Server configuration | `/etc/nextline/nextline.env` |
| Temporary migration files | `/opt/nextline/migration` |
| Public website | `127.0.0.1:8000` → `nextline.chat` |
| Admin website | `127.0.0.1:8082` → `admin.nextline.chat` |
| Telegram bot and background worker | `nextline-bot` systemd service |

**Leave NaijaChase on port 8080 alone.** Nginx should send the public domain to port 8000 and the admin domain to port 8082. A separate admin Nginx draft previously pointed to `127.0.0.2:8080`; check the installed configuration and coordinate with any ongoing Nginx work before changing it.

The app uses the existing MySQL server at `46.225.57.242:23306` and stores its queue in MySQL. This version does not use Redis. Python **3.12 or later**, SSH, rsync, a compatible MySQL server and access to a Python package registry are required.

**Starting fresh with no data to copy?** Complete steps 1–6, skip step 7 entirely, and continue at step 8. You do not need a MySQL dump, an import, or the `SHOW FULL TABLES` command in step 7A. Your new database will start without the old customers and subscriptions.

## 1. Prepare the server and create its virtual environment

**On your Mac**, connect to the server:

```bash
ssh drawback-web01
```

**On drawback-web01**, check which Python versions are installed:

```bash
python3 --version
command -v python3.12
```

The commands below use `python3.12`. If `python3` or another installed Python is version 3.12 or later, you can use that executable instead. If no suitable version or its `venv` module is installed, check `cat /etc/os-release` and install Python and its venv package using that distribution's package manager.

Create the directories and virtual environment:

```bash
sudo install -d -m 0755 -o drawback-admin /opt/nextline /opt/nextline/app
sudo install -d -m 0700 -o drawback-admin /opt/nextline/migration

if [ ! -x /opt/nextline/venv/bin/python ]; then
  python3.12 -m venv /opt/nextline/venv
fi

/opt/nextline/venv/bin/python --version
```

The last command must show Python 3.12 or later. If an existing virtual environment uses an older Python, recreate it with an appropriate interpreter before continuing. `/opt/nextline/venv/bin/python` is created by `python -m venv` on the server; it is separate from your Mac's `.venv`.

## 2. Copy the code from your Mac

Open another terminal **on your Mac**:

```bash
cd /Users/aardvocate/src/car-finder
./deploy.sh --dry-run
./copy-code.sh
```

Review the dry run before copying. `./deploy.sh --dry-run` checks the public templates and runs `./copy-code.sh --dry-run` over SSH. To check the templates offline, run `./deploy.sh --check`.

`./copy-code.sh` uses rsync over SSH to copy the application to `drawback-web01:/opt/nextline/app` and removes obsolete files in the managed source paths. It includes only the public server template `deploy/nextline.env.example` among environment files. It excludes databases, virtual environments and backups. The server's `venv` and `migration` directories are outside the destination. Rsync must be installed on both machines. This script does not install dependencies or restart services.

## 3. Install the Python application

**On drawback-web01:**

```bash
/opt/nextline/venv/bin/python -m pip install /opt/nextline/app
```

This installs the project and its dependencies into the server's virtual environment. It needs access to the package registry. Pip may download the project's `uv_build` build backend; the `uv` command itself is not required. If pip reports that the venv module or pip is missing, install the corresponding Python packages for the server's distribution, then recreate the venv.

## 4. Prepare the MySQL database and user

If the `nextline` database and a working application account already exist, you can reuse them and skip account creation. Otherwise, the provisioner creates the database if needed, creates an application account and grants access limited to that database.

**Connection security:** `46.225.57.242` is a public address. Use verified MySQL TLS, a private network or an encrypted tunnel for provisioning and application traffic. Without a configured CA, the PyMySQL client may use TLS without verifying the server and may fall back to an unencrypted connection. The app needs `MYSQL_SSL_CA` for verified TLS.

**On drawback-web01**, preview the account setup:

```bash
/opt/nextline/venv/bin/python /opt/nextline/app/scripts/provision_mysql.py \
  --admin-host 46.225.57.242 --admin-port 23306 --admin-user root \
  --database nextline --app-user a_db_user \
  --client-host 178.105.142.165 --dry-run
```

Replace `root` with a MySQL administrator that can inspect `mysql.user`, create the database and account, and grant permissions. `178.105.142.165` is the address associated with the server's SSH configuration; confirm the actual source address MySQL sees, which may differ with NAT, a private network or a tunnel. `--dry-run` only prints the proposed operation; it does not connect or validate credentials.

After checking those values and securing the connection, run the live command. For example, with verified TLS and a new account:

```bash
/opt/nextline/venv/bin/python /opt/nextline/app/scripts/provision_mysql.py \
  --admin-host 46.225.57.242 --admin-port 23306 --admin-user root \
  --ssl-ca /path/to/mysql-ca.pem --require-ssl \
  --database nextline --app-user a_db_user \
  --client-host 178.105.142.165
```

`/path/to/mysql-ca.pem` is an example, not an existing file: replace it with the real CA certificate path. Also replace the administrator, source address and, if necessary, the MySQL host with your actual values. The host name or IP must match the certificate. The script prompts for passwords without putting them in your command history.

The script refuses to create another host entry for an existing username because a more specific entry can shadow an existing account. Either choose a dedicated new username or, to reuse an existing exact account without changing its password, specify its existing MySQL host value and add `--reuse-existing-account`. The latter does not change an existing account's TLS requirement. If the administrator can only connect locally on the database server, run the provisioner there with `--admin-socket /path/to/mysql.sock` and a Python environment containing PyMySQL. Database and user creation commit separately, so inspect the database before retrying a partially failed operation.

## 5. Configure Nextline

Use [nextline.env.example](nextline.env.example) for systemd. It shares the application settings in the local template and omits the SQLite path, MySQL root password, three Compose port publishing settings and local Bachs event simulator. Keep the server's MySQL connection, HTTPS cookie settings and admin port 8082 when updating an existing configuration.

**On drawback-web01**, create the server configuration without overwriting an existing one:

```bash
sudo install -d -m 0700 /etc/nextline
sudo test -e /etc/nextline/nextline.env || sudo install -m 0600 /opt/nextline/app/deploy/nextline.env.example /etc/nextline/nextline.env
sudo nano /etc/nextline/nextline.env
sudo chmod 0600 /etc/nextline/nextline.env
```

For an existing installation, the old example setting `OPENAI_MODEL=gpt-6.2-astra` now automatically gives way to the lower-cost role defaults. To set or change individual environment defaults, add these settings to that same file:

```dotenv
OPENAI_CRITERIA_MODEL=gpt-6-luna
OPENAI_CONVERSATION_MODEL=gpt-6-luna
OPENAI_SEARCH_MODEL=gpt-6.1-terra
OPENAI_SCHEDULE_MODEL=gpt-6-luna
```

Deploy and install the updated code, initialize the schema and restart the services as described in the update steps below. Alternatively, keep the existing environment and choose models in **Agent models** after the update. Saved admin selections override environment values and apply to new requests immediately. The bot worker handles the website and scheduled searches too. The admin's Search usage page will show new usage by agent and model.

Fill in the Telegram bot token, OpenAI key, Cloudflare email settings, admin username and password, and the GoodCar key if VIN checks are enabled. Set the MySQL values to the credentials for the account you are actually using:

```dotenv
DATABASE_URL=
CAR_FINDER_REQUIRE_MYSQL=true
MYSQL_HOST=46.225.57.242
MYSQL_PORT=23306
MYSQL_DATABASE=nextline
MYSQL_USER=a_db_user
MYSQL_PASSWORD=your_application_database_password
```

An existing `DATABASE_URL` overrides `MYSQL_*`, so leave it blank when using the individual settings. Use the actual MySQL user you created: for example, set `MYSQL_USER=nextline` if that is your application's user, rather than `a_db_user`. If using verified MySQL TLS, put the real CA certificate somewhere readable by `drawback-admin`, set `MYSQL_SSL_CA` to that path, and use the name or IP on the certificate for `MYSQL_HOST`. Do not put the example `/path/to/mysql-ca.pem` into the environment file. If `MYSQL_SSL_CA` is empty, the connection is not verified and could fall back to unencrypted traffic.

Use the same bot token as the existing installation. If you need pending email verification codes to remain valid, keep the existing `OTP_SECRET`, or the same Cloudflare email token if `OTP_SECRET` was empty. Configure Cloudflare Email Sending for `nextline.chat` with permission to send from `MAIL_FROM`.

Confirm `WEBSITE_HOST=127.0.0.1`, `WEBSITE_PORT=8000`, `ADMIN_HOST=127.0.0.1` and `ADMIN_PORT=8082` match Nginx. Keep the secure-cookie settings enabled for HTTPS. The systemd units require MySQL so they fail instead of silently creating an empty SQLite database. The environment file overrides the unit defaults.

## 6. Install the service definitions

**On drawback-web01:**

```bash
sudo install -m 0644 /opt/nextline/app/deploy/systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
```

This installs the service definitions but does not start the application. The units run as `drawback-admin`; if you need a different service account, edit the `User=` values in all five unit files before installing them and ensure that account can read the required files.

## 7. Move existing customer and subscription data

If this is a fresh installation with no data to copy, skip directly to step 8. The `mysql` commands and certificate path in step 7A are only for a Docker MySQL data import.

Creating a database or user does **not** transfer customers, subscriptions, payment records or usage. If you are moving data, choose the case that describes the database your existing app actually uses:

- **The remote `nextline` database already contains the current data:** use that database; skip the import and continue to step 8.
- **The current data is in local Docker MySQL:** follow step 7A.
- **The current data is in SQLite:** follow step 7B.

Stop the old bot, website and admin for the final copy and keep them stopped through the cutover. Running two Telegram pollers with the same bot token causes conflicts. Do not import into a database with other application data: back it up and verify which database is authoritative first. The procedures below do not merge databases.

### 7A. Copy a local Docker MySQL database

Use this only if the running app's data is in the `mysql` service in this project's Docker Compose setup. **On your Mac**, stop the app services, but leave MySQL running, and make a private dump:

```bash
cd /Users/aardvocate/src/car-finder
DOCKER=/Applications/Docker.app/Contents/Resources/bin/docker
"$DOCKER" compose stop app website admin
umask 077
dump_file=$(mktemp /tmp/nextline-mysql.XXXXXX)

if "$DOCKER" compose exec -T mysql sh -c 'export MYSQL_PWD="$MYSQL_PASSWORD"; exec mysqldump --user="$MYSQL_USER" --single-transaction --quick --no-tablespaces --skip-add-drop-table --skip-add-locks --set-gtid-purged=OFF --default-character-set=utf8mb4 "$MYSQL_DATABASE"' > "$dump_file"; then
  test -s "$dump_file" && printf 'Export saved to %s\n' "$dump_file"
else
  printf 'Export failed; do not import this file.\n' >&2
fi
```

If Docker is elsewhere, change `DOCKER` to its executable. Continue only after the export succeeds and the file is non-empty. The dump contains private customer data. `--skip-add-drop-table` prevents it from automatically dropping existing tables, and `--skip-add-locks` avoids restore-time table locks that the provisioned app account cannot acquire.

**On drawback-web01**, confirm the MySQL client is available:

```bash
command -v mysql
```

If it is missing, install a compatible MySQL client for the server's distribution; a local MySQL server is not required. Check that the target database is empty:

This example uses verified TLS. Replace the CA path and, if needed, the host with the name or IP on the certificate:

```bash
MYSQL_SERVER=46.225.57.242
MYSQL_CA=/path/to/mysql-ca.pem
mysql --ssl-mode=VERIFY_IDENTITY --ssl-ca="$MYSQL_CA" \
  -h "$MYSQL_SERVER" -P 23306 -u a_db_user -p nextline -e 'SHOW FULL TABLES;'
```

Alternatively, use a secured tunnel or private connection and its corresponding client options, address and port. Use your actual target user and database. If the target already has tables, stop and determine which database contains the current data.

**On your Mac**, in the same terminal where `dump_file` was set, copy the successful dump:

```bash
scp "$dump_file" drawback-web01:/opt/nextline/migration/nextline-mysql.sql
```

**On drawback-web01**, in the same server terminal where `MYSQL_SERVER` and `MYSQL_CA` were set, import it into the verified empty database:

```bash
mysql --ssl-mode=VERIFY_IDENTITY --ssl-ca="$MYSQL_CA" \
  -h "$MYSQL_SERVER" -P 23306 -u a_db_user -p nextline < /opt/nextline/migration/nextline-mysql.sql
```

Use the same secured connection and actual credentials as above. An import failure may leave some tables or rows in the target: inspect it before retrying, and do not start the new app on a partial import. Keep the source and backup until you have verified the deployed data, then remove temporary copies according to your backup policy.

### 7B. Copy an existing SQLite database

Use this only if the currently running app uses SQLite. Stop the app and confirm the source is the active database, not an old proof-of-concept file.

**On the machine holding that database**, for example your Mac, make a consistent backup and copy it to the server. Substitute the actual source path if it differs from `var/car-finder.sqlite3`:

```bash
cd /Users/aardvocate/src/car-finder
umask 077
snapshot=$(mktemp /tmp/nextline-sqlite.XXXXXX)
test -s var/car-finder.sqlite3 &&
  sqlite3 var/car-finder.sqlite3 ".backup '$snapshot'" &&
  scp "$snapshot" drawback-web01:/opt/nextline/migration/car-finder.sqlite3
```

Check that the commands succeeded and the copied file is readable by `drawback-admin` and not world-readable. Then **on drawback-web01**:

```bash
sudo systemctl start nextline-sqlite-import
sudo journalctl -u nextline-sqlite-import -n 50 --no-pager
```

The importer creates the target tables and refuses to copy into non-empty application tables. It preserves the source and copies supported records including customers, subscriptions, website identities, verified emails, usage and conversations. It is not a database merge.

## 8. Initialize or update application tables

After any required import, **on drawback-web01**:

```bash
sudo systemctl start nextline-schema
sudo journalctl -u nextline-schema -n 50 --no-pager
```

This creates missing application tables without deleting existing rows or resetting in-flight inbox work. It uses the MySQL credentials in the protected environment file. If it fails, check its journal, connectivity, grants and TLS settings before starting the app. This is a one-shot service, so it can be inactive after a successful run.

## 9. Check the ports and Nginx

**On drawback-web01**, check the intended ports before the first start:

```bash
/opt/nextline/venv/bin/python /opt/nextline/app/scripts/check_nextline_ports.py
```

Both `127.0.0.1:8000` and `127.0.0.1:8082` should be available. If either is occupied, inspect it with `sudo ss -lntp` and resolve the conflict before starting Nextline. If you choose a different port, update both the environment file and its Nginx upstream. Do not stop NaijaChase or change its port 8080.

Check the **actual installed** Nginx sites: `nextline.chat` must proxy to `http://127.0.0.1:8000` and `admin.nextline.chat` to `http://127.0.0.1:8082`. The separate draft previously referenced `/etc/nginx/sites-available/008-admin.nextline.chat` and `127.0.0.2:8080`; the installed file may differ. Coordinate any change with the other Nginx work. After editing Nginx, test before reloading:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

Restrict access to the admin hostname with Cloudflare Access or another access control in addition to the admin password.

## 10. Start the services and verify

Once the correct database is ready and the old Telegram bot is stopped, **on drawback-web01**:

```bash
sudo systemctl enable --now nextline-bot nextline-website nextline-admin
sudo systemctl status nextline-bot nextline-website nextline-admin --no-pager
sudo journalctl -u nextline-bot -u nextline-website -u nextline-admin -n 100 --no-pager
curl -fsS http://127.0.0.1:8000/api/session
curl -fsS http://127.0.0.1:8082/api/session
```

The session endpoints should respond even before you sign in. Then check `https://nextline.chat` and `https://admin.nextline.chat`, send a real email verification code, and test both Telegram and website chat. Sign in with the same verified email and confirm the existing subscription, customers and payment records are present. Check the service journals if a step fails; keep the old installation stopped while the new bot is using its token.

### If the admin hostname opens another application

If `admin.nextline.chat` has no Nginx virtual host, Nginx can serve a different site's default configuration. Once DNS resolves and `nextline-admin` is running, the installer can create a dedicated virtual host and certificate:

```bash
sudo bash /opt/nextline/app/scripts/setup_nextline_admin_nginx.sh --check
sudo bash /opt/nextline/app/scripts/setup_nextline_admin_nginx.sh
```

The installer checks that `127.0.0.1:8082` serves the Nextline admin, refuses to overwrite an existing admin virtual host and rolls back its new site if setup fails. It waits for Nginx to activate each configuration and reuses a valid certificate at `/etc/letsencrypt/live/admin.nextline.chat/` if one was already issued. A rollback removes the new Nginx site, not an issued certificate. If your Nextline admin uses a different loopback address, pass `--upstream IP:PORT` to both commands. It leaves the public website and other application configurations intact. If the preflight reports an existing admin site, inspect that configuration rather than replacing it blindly.

## Updating an existing deployment

Schedule a maintenance window and back up the database before changes, particularly schema changes.

For a routine code update with the existing schema and installed units, run `./deploy.sh --dry-run` on your Mac to preview the transfer, then `./deploy.sh` to deploy. The script checks the public templates for missing, unexpected or duplicate keys and populated credential fields. It confirms that `/etc/nextline/nextline.env` exists and is nonempty before stopping services. It then copies the code, installs the package and restarts the services. A failure after shutdown leaves services stopped until you resolve the problem and restart them.

The script leaves the contents of `/etc/nextline/nextline.env` untouched. Review any new settings in the server template and use `sudoedit /etc/nextline/nextline.env` on the server to set production values. For updates that include schema or unit changes, use the full procedure below.

**On drawback-web01:**

```bash
sudo systemctl stop nextline-bot nextline-website nextline-admin
```

**On your Mac:**

```bash
cd /Users/aardvocate/src/car-finder
./copy-code.sh --dry-run
./copy-code.sh
```

Review the dry run before syncing. **On drawback-web01**, install the updated package and unit definitions, update the schema and restart:

```bash
/opt/nextline/venv/bin/python -m pip install /opt/nextline/app &&
sudo install -m 0644 /opt/nextline/app/deploy/systemd/*.service /etc/systemd/system/ &&
sudo systemctl daemon-reload &&
sudo systemctl start nextline-schema &&
sudo systemctl restart nextline-bot nextline-website nextline-admin
sudo systemctl status nextline-bot nextline-website nextline-admin --no-pager
```

`copy-code.sh` does not change `/etc/nextline/nextline.env` or restart services. Check the journals if installation, schema initialization or restart fails.

The schema service creates the subscription tables, `bachs_orders`, `bachs_events`, `vin_credits` and `manual_search_attempts`. Existing subscriptions and historical payment records are retained. The MySQL account needs its usual database-scoped `CREATE` and `INDEX` privileges. An existing `bachs_orders.charged_currency` column shorter than 64 characters also requires `ALTER` once. Schema initialization widens the column to store crypto network identifiers such as `BNB_BEP20`.

### Bachs payments

For the first production switch, use the [step-by-step Bachs rollout](BACHS.md). It covers live products, the existing MySQL server, verification and recovery.

Keep checkout disabled until the [Bachs configuration](../docs/bachs.md#configuration) is complete. In production, use separate live products, the live key and the signing secret for `https://nextline.chat/api/bachs/webhook`. Use the deployed hostname if it differs. Subscribe to `checkout.completed`, `collection.succeeded`, `collection.failed` and `checkout.expired`. Forward the request body unchanged with the Bachs signature headers. Set `WEBSITE_PUBLIC_URL` to the public HTTPS origin in `/etc/nextline/nextline.env` so both the Telegram sign-in link and checkout return links use the correct website. The bot, website and admin share the database. Use a separate database for tests.

For VIN reports, set `GOODCAR_API_KEY` and `WEBSITE_PUBLIC_URL` in `/etc/nextline/nextline.env`. Restart the bot and website. The website needs outbound HTTPS access to GoodCar to display the original public report through the WeSabiCars link; no R2 bucket or credentials are needed.
