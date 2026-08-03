# Tesla Vent / Close Scheduler (AWS EC2)

Automatically **vent** your Tesla's windows every day at **09:00** and **close**
them every day at **18:00** (Europe/Amsterdam), running on an AWS EC2 instance.

## How it works

```
 cron / systemd timer  ->  tesla_windows.py  ->  tesla-http-proxy (localhost:4443)  ->  Tesla Fleet API  ->  your car
                                (Python)            (signs the command)                    (EU region)
```

`window_control` (vent/close) is a **vehicle command**. On all Fleet-API-era
Teslas these must be **cryptographically signed** with a *virtual key* paired to
the car. You do not sign them yourself — Tesla's official `tesla-http-proxy`
(from [`teslamotors/vehicle-command`](https://github.com/teslamotors/vehicle-command))
does the signing. The Python script just manages the OAuth token, wakes the car,
and POSTs the command to the local proxy.

- **vent**: `lat`/`lon` are ignored (sent as `0,0`). A **rain guard** checks
  today's forecast (Open-Meteo, no API key) and skips venting if rain is
  expected — see "Rain guard" below.
- **close**: Tesla requires coordinates near the car (except M3-platform cars).
  The script reads the car's own location and passes that, satisfying the check.
  This needs the `vehicle_location` scope; otherwise set `TESLA_CLOSE_LATLON`.

<img width="1011" height="462" alt="image" src="https://github.com/user-attachments/assets/182c75cc-4d85-4d8e-8c6a-547b0bc366b6" />
<img width="890" height="459" alt="image" src="https://github.com/user-attachments/assets/13872340-16dd-4592-86b2-d756f086c2f4" />

## Files

| File | Purpose |
|------|---------|
| `tesla_windows.py` | Main script: `python tesla_windows.py vent\|close` |
| `requirements.txt` | Python deps (`requests`) |
| `tesla.env.example` | Env/config template -> `/opt/tesla/tesla.env` |
| `token.json.example` | OAuth token cache seed -> `/opt/tesla/token.json` |
| `systemd/` | Proxy service + vent/close services & timers |

---

## Setup order (do these in sequence)

This is the full path from nothing to a car that responds to scheduled commands.
Each numbered section below expands one step.

1. **Fleet API app** — create it at developer.tesla.com; note `client_id`/`client_secret`.
2. **Generate the command-signing keypair** (`tesla-keygen`) → `fleet-private-key.pem` + `fleet-public-key.pem`.
3. **Host the public key** at `https://<domain>/.well-known/appspecific/com.tesla.3p.public-key.pem`
   over a trusted cert, **not behind a reverse proxy** → set it as the app's Allowed Origin.
4. **Register the domain** with Tesla (`partner_accounts`, using a partner token).
5. **Pair the virtual key** to the car via the phone app (`https://tesla.com/_ak/<domain>`).
6. **Get an OAuth refresh token** (user login, with `vehicle_cmds` etc. scopes).
7. **Deploy on EC2**: run `tesla-http-proxy`, install the Python script, schedule with cron.

Steps 3–4 are where most people get stuck (see the reverse-proxy note in §3).

### 1. Create the Fleet API app & confirm what you already have

Create an app at developer.tesla.com and note the `client_id` and `client_secret`
(the secret is shown only once — regenerate it if lost).

Already partway through? Quick checks:
- **Virtual key paired?** Open `https://tesla.com/_ak/<your-domain>` on the phone
  paired to the car, or look in the car: *Controls > Locks* lists paired keys.
- **End-to-end working?** If `window_control` through the proxy returns
  `{"result": true}` you're done; `unpaired` / `key not on allow-list` / 401
  means you still need steps 2–5.

### 2. Generate the command-authentication (virtual) key

Install Go, then:

```bash
git clone https://github.com/teslamotors/vehicle-command.git
cd vehicle-command
go build ./...
go install ./cmd/...   # installs tesla-keygen, tesla-http-proxy, tesla-control

# NOTE: go install puts binaries in $(go env GOPATH)/bin, which may not be on
# your PATH. Either add it, or call tesla-keygen by full path:
export PATH="$PATH:$(go env GOPATH)/bin"

# Generate the EC private key used to sign commands + its public key
tesla-keygen -key-file fleet-private-key.pem create > fleet-public-key.pem
```

If `tesla-keygen: command not found`, the PATH export above is missing. If
`go install` produced nothing, your Go is likely too old (need 1.20+) — install
a newer Go from <https://go.dev/dl/> (use the `arm64` build on t4g/Graviton).

### 3. Host the public key & set it as the Allowed Origin

The "domain" is **not** your EC2 host. Requirements Tesla enforces:

1. A real domain you control, set as the **Allowed Origin** in your app.
2. Serves the public key over HTTPS with a **publicly trusted** cert at exactly:
   ```
   https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem
   ```
3. Returns **200** with the raw PEM (no redirect, no HTML, no auth).
4. **NOT behind a reverse proxy.** Tesla actively rejects domains fronted by a
   reverse proxy — notably **Cloudflare's proxy (orange cloud)** — with:
   *"Domain is not valid. Please ensure it is registered with a certificate
   authority, does not include 'Tesla', and is not being used with a reverse
   proxy setup."* It also rejects `*.amazonaws.com`, IPs, and self-signed hosts.

Your EC2 box never needs to be publicly reachable (outbound only), so host the
key anywhere that satisfies the above. Pick **one** of these proven options:

**Option A — Cloudflare Pages (simplest if your DNS is on Cloudflare).**
Uses the free `*.pages.dev` domain, which passes Tesla's check (valid cert, no
reverse-proxy flag). Do **not** try to serve the key through your Cloudflare-
proxied apex domain — that's the reverse-proxy rejection above.

```bash
mkdir -p site/.well-known/appspecific
cp fleet-public-key.pem site/.well-known/appspecific/com.tesla.3p.public-key.pem
cd site && zip -r ../site.zip .well-known && cd ..   # keep the dotfolder
```
Cloudflare dashboard → Workers & Pages → Create → **Pages** → Upload assets →
upload `site.zip` → deploy. You get e.g. `merijnd-tesla.pages.dev`. Use that as
your domain everywhere below.

**Option B — AWS S3 + CloudFront (AWS-native, own domain via subdomain).**
CloudFront is accepted by Tesla. Because your DNS is external, use a **subdomain**
(apex can't be a CNAME) e.g. `tesla.merijndebeer.tech`:
- Private S3 bucket with the key at the `.well-known/...` path.
- ACM cert in **us-east-1** for the subdomain (DNS-validated).
- CloudFront distribution: S3 origin + OAC, alternate domain = the subdomain, ACM cert.
- At your DNS provider: `tesla.merijndebeer.tech CNAME <dist>.cloudfront.net`.

**Option C — self-hosted origin (own apex domain).**
nginx/Apache on a server with a **Let's Encrypt** cert, DNS pointed straight at
it (**DNS-only / grey cloud** in Cloudflare, port 443 open). Most work.

**Verify (any option) — this must pass before registering:**
```bash
curl -sSv https://<your-domain>/.well-known/appspecific/com.tesla.3p.public-key.pem
# want: "SSL certificate verify ok", HTTP 200, and your real -----BEGIN PUBLIC KEY-----
```

**Set the Allowed Origin:** developer.tesla.com → your app → Allowed Origin =
`https://<your-domain>`. If it errors with the reverse-proxy message, your host
is still proxied — switch to Option A/B/C above.

**Get a partner token, then register the domain with Tesla** (per region):

```bash
export CLIENT_ID='<your real client id>'
export CLIENT_SECRET='<your real client secret>'

PARTNER_TOKEN=$(curl -s --request POST \
  'https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token' \
  --header 'Content-Type: application/x-www-form-urlencoded' \
  --data-urlencode 'grant_type=client_credentials' \
  --data-urlencode "client_id=$CLIENT_ID" \
  --data-urlencode "client_secret=$CLIENT_SECRET" \
  --data-urlencode 'scope=openid vehicle_device_data vehicle_cmds vehicle_charging_cmds' \
  --data-urlencode 'audience=https://fleet-api.prd.eu.vn.cloud.tesla.com' \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')

curl -X POST \
  -H "Authorization: Bearer $PARTNER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"domain":"tesla.merijndebeertech.workers.dev"}' \
  https://fleet-api.prd.eu.vn.cloud.tesla.com/api/1/partner_accounts
```

`<your-domain>` must match the Allowed Origin's root domain, be lowercase, and
have no `https://` or path. A partner token is a `client_credentials` grant (not
your refresh token). Use your **real** app credentials — the literal
`your-client-id`/`your-client-secret` placeholders return an error with no
`access_token`. The `audience` must match your region (EU here). Common failures:
`invalid_client` (wrong id/secret), `Invalid domain` (bad format / not yours),
`No authorization token received` (empty `$PARTNER_TOKEN`).

Confirm registration succeeded:
```bash
curl -s -H "Authorization: Bearer $PARTNER_TOKEN" \
  "https://fleet-api.prd.eu.vn.cloud.tesla.com/api/1/partner_accounts/public_key?domain=<your-domain>"
# returns the public key Tesla fetched from your domain
```

### 4. Pair the virtual key to the car

On the phone paired to the vehicle, open:

```
https://tesla.com/_ak/tesla.merijndebeertech.workers.dev
```

Tap through in the Tesla app to add the key. **Sit in / be near the car** when
prompted. After this, the car will accept commands signed by your private key.

### 5. Get an OAuth refresh token

This is the `authorization_code` flow: log in via browser, copy the `code` from
the redirect, exchange it for tokens. The `refresh_token` is what the EC2 script
runs on. Docs:
<https://developer.tesla.com/docs/fleet-api/authentication/third-party-tokens>

**Prereq:** register a **Redirect URI** in your app (developer.tesla.com → your
app → *Allowed Redirect URI(s)*), e.g. `https://<your-domain>/auth/callback`
(it need not be a real page — you only read the `code` from the address bar) or
`http://localhost:3000/callback`. Log in as the account that owns the car.

```bash
export CLIENT_ID='<your real client id>'
export CLIENT_SECRET='<your real client secret>'
export REDIRECT_URI='https://<your-domain>/auth/callback'   # must exactly match a registered Redirect URI
export STATE=$(openssl rand -hex 16)

# 1. Open this URL in a browser, log in, approve (offline_access => refresh token):
echo "https://auth.tesla.com/oauth2/v3/authorize?response_type=code&client_id=$CLIENT_ID&redirect_uri=$REDIRECT_URI&scope=openid%20offline_access%20vehicle_device_data%20vehicle_cmds%20vehicle_location&state=$STATE&locale=en-US&prompt=login"

# 2. Copy the ?code=... value from the redirect URL (expires in minutes), then:
export CODE='<paste code>'
curl --request POST \
  'https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token' \
  --header 'Content-Type: application/x-www-form-urlencoded' \
  --data-urlencode 'grant_type=authorization_code' \
  --data-urlencode "client_id=$CLIENT_ID" \
  --data-urlencode "client_secret=$CLIENT_SECRET" \
  --data-urlencode "code=$CODE" \
  --data-urlencode "audience=https://fleet-api.prd.eu.vn.cloud.tesla.com" \
  --data-urlencode "redirect_uri=$REDIRECT_URI"
```

Save the `refresh_token` from the response into `/opt/tesla/token.json`:
```json
{ "refresh_token": "<paste>", "access_token": "", "expires_at": 0 }
```

Notes: scopes **must** include `openid` + `offline_access` or you get no refresh
token. The `code` expires in minutes. The refresh token rotates on each use —
the script persists the new one automatically (don't reuse an old one).

---

## EC2 deployment

### 1. Launch an instance

- A **t4g.nano / t3.micro** is plenty (the script is idle 99.99% of the time).
- Amazon Linux 2023 or Ubuntu 22.04+ (both have systemd v240+ for tz-aware timers).
- No inbound ports required — everything is outbound HTTPS. The proxy listens on
  `localhost` only. Lock the security group down to SSH from your IP.

### 2. Install and lay out files

```bash
sudo useradd --system --create-home --home-dir /opt/tesla tesla
sudo mkdir -p /opt/tesla
sudo dnf install -y python3 python3-pip git golang   # AL2023
# Ubuntu: sudo apt-get update && sudo apt-get install -y python3-venv python3-pip git golang-go

# Build the proxy (see "Tesla setup" step 2) and install the binary:
sudo cp $(go env GOPATH)/bin/tesla-http-proxy /usr/local/bin/

# Copy this project's files
sudo cp tesla_windows.py /opt/tesla/
sudo cp requirements.txt /opt/tesla/

# Python venv
sudo python3 -m venv /opt/tesla/venv
sudo /opt/tesla/venv/bin/pip install -r /opt/tesla/requirements.txt
```

### 3. Place the keys and config

```bash
# The command-signing private key from tesla-keygen:
sudo cp fleet-private-key.pem /opt/tesla/

# The proxy's own HTTPS cert (self-signed, localhost):
openssl req -x509 -nodes -newkey ec \
  -pkeyopt ec_paramgen_curve:secp521r1 -pkeyopt ec_param_enc:named_curve \
  -subj '/CN=localhost' -keyout tls-key.pem -out tls-cert.pem -sha256 -days 3650 \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
  -addext "extendedKeyUsage=serverAuth" \
  -addext "keyUsage=digitalSignature,keyCertSign,keyAgreement"
# NOTE: the subjectAltName is required — modern Python verifies the hostname
# against the SAN, not the CN. Without it you get "certificate is not valid
# for 'localhost'" when the script calls the proxy.
sudo cp tls-key.pem tls-cert.pem /opt/tesla/

# Config + token
sudo cp tesla.env.example   /opt/tesla/tesla.env      # then edit it
sudo cp token.json.example  /opt/tesla/token.json     # paste your refresh_token

sudo chown -R tesla:tesla /opt/tesla
sudo chmod 600 /opt/tesla/tesla.env /opt/tesla/token.json \
               /opt/tesla/fleet-private-key.pem /opt/tesla/tls-key.pem
```

Edit `/opt/tesla/tesla.env` with your `TESLA_CLIENT_ID`, `TESLA_CLIENT_SECRET`,
and `TESLA_VIN`. (Base URL is already the EU endpoint.)

> Note: `tesla-http-proxy` can read the signing key from the OS keyring instead
> of `-key-file`. The provided unit uses a `-key-file` on disk, which is simplest
> on a headless server. If you prefer the keyring, drop `-key-file` and set
> `TESLA_KEY_NAME`/`TESLA_KEYRING_TYPE` in `tesla.env`.

### 4. Start the proxy

```bash
sudo cp systemd/tesla-http-proxy.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tesla-http-proxy
sudo systemctl status tesla-http-proxy      # should be "active (running)"
```

### 5. Test manually before scheduling

```bash
sudo -u tesla bash -c 'set -a; . /opt/tesla/tesla.env; \
  /opt/tesla/venv/bin/python /opt/tesla/tesla_windows.py vent'
```

Watch the car's windows crack open. Then try `close`.

---

## Scheduling

### Option A — cron (you chose this)

cron obeys the **system timezone**, so set the box to Amsterdam and DST is
handled automatically:

```bash
sudo timedatectl set-timezone Europe/Amsterdam   # confirm: timedatectl
```

Edit the `tesla` user's crontab (`sudo crontab -u tesla -e`):

```cron
# m h dom mon dow  command
0 9 * * *  set -a; . /opt/tesla/tesla.env; /opt/tesla/venv/bin/python /opt/tesla/tesla_windows.py vent  >> /opt/tesla/vent.log 2>&1
0 18 * * * set -a; . /opt/tesla/tesla.env; /opt/tesla/venv/bin/python /opt/tesla/tesla_windows.py close >> /opt/tesla/close.log 2>&1
```

The proxy must be running (step 4). Because cron doesn't declare a dependency on
the proxy, keep the proxy as an `enable`d systemd service so it auto-starts on boot.

### Option B — systemd timers (recommended, DST-safe, declares proxy dependency)

Timezone is baked into the timer (`... Europe/Amsterdam`) so it works regardless
of the box's timezone, and the services `Require=` the proxy:

```bash
sudo cp systemd/tesla-vent.service systemd/tesla-close.service \
        systemd/tesla-vent.timer   systemd/tesla-close.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tesla-vent.timer tesla-close.timer
systemctl list-timers 'tesla-*'    # verify next run times
```

---

## Rain guard

Before venting, the script queries Open-Meteo for today's forecast and **skips
the vent** (exits 0, does not wake the car) if either:

- daily precipitation ≥ `TESLA_RAIN_MM_THRESHOLD` (default `0.2` mm), or
- max precipitation probability ≥ `TESLA_RAIN_PROB_THRESHOLD` (default `50`%).

The check **fails open**: if the weather API is unreachable, it logs a warning
and vents anyway rather than leaving you unable to air out the car.

**Recommended:** set `TESLA_WEATHER_LATLON` to your parking spot in `tesla.env`.
Without it the script falls back to `TESLA_CLOSE_LATLON`, then to reading the
car's location — but the latter only works while the car is awake, so a fixed
coordinate is more reliable for a morning job. Set `TESLA_WEATHER_GUARD=false`
to disable the guard entirely. Only the `vent` command is affected; `close`
always runs.

## Operations & troubleshooting

- **Logs**: cron -> `/opt/tesla/*.log`; systemd -> `journalctl -u tesla-vent`,
  `journalctl -u tesla-http-proxy`.
- **Token rotation**: Tesla rotates the refresh token on each refresh; the script
  writes the new one back to `token.json` automatically. Keep that file writable
  by the `tesla` user.
- **`close` fails / "not in range"**: ensure the `vehicle_location` scope is
  granted, or hardcode `TESLA_CLOSE_LATLON` in `tesla.env` (your home coords).
- **Car asleep / vent no-op**: the script wakes the car first and waits up to
  `TESLA_WAKE_TIMEOUT` seconds. Increase it on flaky connectivity.
- **Signing errors** (`unpaired`, `key not on allow-list`, 401 from proxy):
  the virtual key isn't paired to the car — redo Tesla setup step 4.
- **Region**: this is configured for **EU** (`...eu.vn.cloud.tesla.com`). If your
  account is NA/APAC, change `TESLA_FLEET_API_BASE` in `tesla.env`.

## Security notes

- All secrets live under `/opt/tesla` with `600` perms, owned by the `tesla` user.
- The proxy binds `localhost` only — no inbound access to the signing endpoint.
- Consider storing `client_secret`/refresh token in AWS SSM Parameter Store or
  Secrets Manager and loading them at boot instead of a plaintext env file.
```
