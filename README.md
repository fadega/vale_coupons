# Vale Community 20 coupon tracker

A small web app for Vale Italian Gelato & Coffee (Edmonton). Staff type or scan a coupon code and the app says whether it is valid, unused and unexpired, works out the 20% discount to enter on the till, and records the redemption. A code can only be redeemed once, even if two cashiers try at the same moment.

It is one Python file (standard library only, no packages to install) plus one SQLite database file. It does not talk to Epos Now or VoucherCart; the cashier still applies the discount on the till using the "Community 20%" discount reason.

## Run it on your computer

```
STAFF_PIN=1234 OWNER_PIN=987654 python3 server.py
```

Open http://localhost:8080. The first start creates `data/vale.db` and loads the 50 codes from `codes.csv`.

## Who can do what

| | Staff PIN | Owner PIN |
|---|---|---|
| Check a code and redeem it | yes | yes |
| See the code list, mark codes as given out | no | yes |
| See redemptions, undo one (name and reason required) | no | yes |
| Export the tracker as CSV | no | yes |

Staff never see the full code list, so a cashier cannot copy unused codes.

## Settings (environment variables)

| Name | Default | Meaning |
|---|---|---|
| `STAFF_PIN`, `OWNER_PIN` | none, required | Sign-in PINs. The server refuses to start without them. |
| `PERCENT` | 20 | Discount percent |
| `START`, `EXPIRY` | 2026-12-02, 2027-01-31 | First and last valid day (Edmonton time) |
| `TERMS` | food and drinks, one use... | Rules text shown to the cashier |
| `DB_PATH` | `data/vale.db` | Where the database file is |
| `TRUST_PROXY` | 0 (1 in Docker) | Read the visitor address from `X-Forwarded-For` (only behind your own proxy) |
| `PORT`, `HOST` | 8080, 0.0.0.0 | Listen address |
| `SESSION_DAYS` | 14 | How long a sign-in lasts on a device |
| `BACKUP_DIR`, `BACKUP_KEEP`, `BACKUP_EVERY_HOURS` | `<db folder>/backups`, 30, 6 | Automatic backups |

## Deploy on the akili-clients server (Docker)

1. Copy this folder to the server, for example `/opt/vale-coupons`.
2. `cp .env.example .env` and set `STAFF_PIN` and `OWNER_PIN`.
3. `docker compose up -d --build`
4. Check: `curl http://127.0.0.1:8087/healthz` returns `{"ok": true}`.
5. Put a subdomain you control in front of it, for example `coupons.yourdomain.com`, with HTTPS. nginx example:

```
server {
    server_name coupons.yourdomain.com;
    location / {
        proxy_pass http://127.0.0.1:8087;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Then `certbot --nginx -d coupons.yourdomain.com`. With Coolify, deploy from the Dockerfile instead, set the same environment variables, add a persistent storage mount at `/data`, and attach the domain.

Use `X-Forwarded-For $remote_addr` exactly as above so visitors cannot fake their address and skip the rate limits.

## Back up

The server makes a backup by itself, with no cron line needed. On start and every 6 hours it writes `vale-YYYY-MM-DD.db` (one file per day) to `/data/backups` and keeps the newest 30. Settings: `BACKUP_DIR`, `BACKUP_KEEP`, `BACKUP_EVERY_HOURS`.

Those copies sit in the same Docker volume as the database, so they do not protect against losing the server. The owner can press **Download backup** in the Settings tab to get a fresh copy at any time. Manual command:

```
docker compose exec vale-coupons python3 server.py backup /data/backup-$(date +%F).db
docker cp vale-coupons:/data/backup-$(date +%F).db .
```

To restore, stop the container and replace `/data/vale.db` with a backup file.

## Settings tab (owner)

- **Backups:** latest automatic backup time and the Download backup button.
- **Cashier names:** one name per line. When the list has names, the Redeem screen shows a dropdown and the server accepts only those names. Empty list means any name can be typed.
- **Change a PIN:** change the staff or owner PIN (needs the current owner PIN). The new PIN is stored hashed in the database and wins over `.env`. Changing the staff PIN signs all staff devices out. If the owner PIN is forgotten, run `docker compose exec vale-coupons python3 server.py reset-pins` to go back to the PINs in `.env`.

## Codes tab (owner)

Tick codes (or use "Select next not given out" to pick a batch of 10) and mark them all as given out with one name, channel and date. "Print list" prints the codes in the current filter on a clean white page.

## Changing codes

- More codes: `docker compose exec vale-coupons python3 server.py import /app/new_codes.csv` (CSV with a `code` column; existing codes are kept). Copy the file into the container first.
- Different dates or percent: edit `.env` and run `docker compose up -d`.

## After the campaign

Export the CSV, then remove the container and its data (`docker compose down -v`). Recipient names are personal information, so do not keep them longer than needed.

## Tests

```
python3 -m unittest discover -s tests -v
```

Covers sign-in and rate limits, code lookup, the discount rounding, double redemption (including 25 simultaneous attempts), retries, expiry, owner-only actions, undo and export.

## How double use is prevented

The `redemptions` table has a unique index on `code` for rows that are not undone. Redeeming is an insert inside a database transaction, so the database itself refuses a second live redemption. Every redeem and undo is also written to an `audit` table.
