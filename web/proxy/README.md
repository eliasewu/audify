# Exposing the dashboard beyond localhost

This directory ships a reference **nginx** configuration for safely putting
the dashboard on a non-loopback network. The dashboard's local-only default
is `0.0.0.0:7171` with optional auth gating — that is enough for a workstation
on a trusted LAN but it is **not** enough for the public internet,
untrusted Wi-Fi, or any environment where HTTP-Basic credentials would fly
base64-over-plaintext.

You almost certainly want this layer in front of the dashboard before
pointing other humans at it.

## What this gives you

- **TLS termination**: the proxy handles TLS, so the auth header in transit
  is encrypted.
- **HTTP→HTTPS redirect**: there is no plaintext bug-of-the-century
  sub-mode because plain HTTP 301s to HTTPS unconditionally.- **Per-IP rate-limit**: 5 req/s sustained, ~5-burst. Even at home-LAN
  scale this doesn't bother a real user and crushes brute-force scans
  of the Basic-Auth gate.
- **Security headers**: `Strict-Transport-Security`, `X-Content-Type-Options`,
  `Referrer-Policy`, `X-Frame-Options`. The dashboard already sends sane
  defaults; nginx adds the transport-layer guarantees.
- **Tighter upload ceiling**: the edge rejects bodies over ~220 MB up-front
  (the dashboard's own cap is 200 MB / ~209.7 MiB).

What this layer deliberately does **not** do:

- It does **not** add a second auth check. Authentication stays inside the
  dashboard (`DASHBOARD_TOKEN` / `DASHBOARD_USERNAME`+`DASHBOARD_PASSWORD`)
  so all credential handling happens under one roof, with one
  constant-time comparison path.
- It does **not** rewrite paths, buffer uploads differently, or change
  the dashboard's behavior in any way the dashboard cannot itself verify.

## Operational checklist

Do these steps in order.

### 1. Bind the dashboard to loopback only

The dashboard's launcher reads `HOST` and `PORT` from the environment
(see `web/start.sh`). Stop any running instance and (re)start it bound to
loopback so **only** the proxy can ever reach it:

```bash
./web/start.sh --stop
HOST=127.0.0.1 PORT=7171 ./web/start.sh --background
```

Verifying:

```bash
ss -ltn | grep 7171   # should print only 127.0.0.1:7171
```

If the line shows `0.0.0.0:7171` or `*:7171`, restart the dashboard —
something is overriding `HOST`.

### 2. Get a TLS certificate

Pick the path that matches your environment.

**Public domain, public users:**

```bash
# Use certbot with the webroot or standalone plugin. NixOS / Debian / Ubuntu
# all package `certbot`. The exact incantation depends on whether nginx is
# already serving on :80.
sudo certbot certonly --nginx -d YOUR_DOMAIN
```

Certbot will produce `/etc/letsencrypt/live/YOUR_DOMAIN/fullchain.pem`
and the matching `privkey.pem` — point nginx at those.

**LAN-only or local-only, no public DNS:** use [`mkcert`](https://github.com/FiloSottile/mkcert)
(or your distro's `step` if you have HashiCorp tools around). The point is
to get a cert your operators' machines trust without a public CA path.

```bash
mkcert YOUR_LAN_IP   # produces _wildcard.pem / _wildcard-key.pem somewhere
```

Paste those paths into `web/proxy/nginx.conf` (see *Where the files go* below).

**Internal CA:** drop the cert + key wherever your CA's chain lives and edit
the `ssl_certificate` / `ssl_certificate_key` lines to point at them.

### 3. Place the nginx config

Copy `web/proxy/nginx.conf` to your nginx snippet directory (path varies):

```bash
# Debian / Ubuntu
sudo cp web/proxy/nginx.conf /etc/nginx/sites-available/dashboard
sudo ln -s /etc/nginx/sites-available/dashboard /etc/nginx/sites-enabled/dashboard

# RHEL / Fedora
sudo cp web/proxy/nginx.conf /etc/nginx/conf.d/dashboard.conf
```

Then edit the copy and replace the placeholders:

- `YOUR_DOMAIN_OR_LAN_IP` — host or LAN IP that operators will type
- `/path/to/fullchain.pem` / `/path/to/privatekey.pem` — your cert + key
- `/var/log/nginx/dashboard.access.log` / `…error.log` — log paths, or
  delete those lines if you let nginx use the global default

### 4. Lint + reload

```bash
sudo nginx -t            # continues to "syntax is ok" / "test is successful"
sudo systemctl reload nginx
```

If `nginx -t` flags an error, the offending line is printed — most commonly a
typo in the cert path or a missing `server_name` match.

### 5. Verify end-to-end

```bash
# 1. Plain HTTP must redirect to HTTPS.
curl -i http://YOUR_DOMAIN_OR_LAN_IP/api/health     # → 301 Location: https://...

# 2. HTTPS with no auth must 401 (the dashboard is the only source of auth).
curl -i https://YOUR_DOMAIN_OR_LAN_IP/api/health    # → 401 WWW-Authenticate: ...

# 3. HTTPS with the dashboard's auth must work.
curl -i -u 'YOUR_DASHBOARD_USERNAME:YOUR_DASHBOARD_PASSWORD' \
     https://YOUR_DOMAIN_OR_LAN_IP/api/health      # → 200 {"status":"ok"...}

# 4. From a second machine on the LAN, verify the dashboard's loopback
#    binding is doing its job:
curl -i http://YOUR_DOMAIN_OR_LAN_IP:7171/api/health   # → connection refused
```

If step 1 doesn't redirect, you'll know to fix the HTTP server-block.
If step 4 succeeds, the dashboard is still reachable directly and you
should restart it with `HOST=127.0.0.1`.

### 6. Firewall posture

The proxy listens on 80 + 443 (or 443 only, if you skipped the HTTP→HTTPS
block). The dashboard listens on **127.0.0.1:7171** only. Default LAN
firewalls that already allow 443 inbound are fine; you only need to open
additional ports if your router has a non-default policy.

A minimum rule set:

```bash
# Public-facing surface (what reaches nginx).
sudo ufw allow 443/tcp

# Dashboard loopback: must NOT be exposed.
# Don't run: sudo ufw allow 7171
```

If you run a higher-friction setup (WireGuard / Tailscale / a corporate
VPN), put the proxy on the VPN interface instead of the public one and
forward 443 via your VPN. Either way, the dashboard's `127.0.0.1` binding
remains the ultimate guarantee that nothing on the LAN can bypass the
proxy.

## What if nginx isn't right for you?

This repo chose nginx because `limit_req` is built in, the config is plain,
and the proxy problem (TLS + per-IP rate-limit + header hardening) is
small. If your environment already runs Caddy or Traefik, the same
guarantees can be had with one of those, but they're not in-tree because
keeping nginx config files out-of-date alongside dashboard changes is
already enough surface area for one project.

To swap: copy the operational checklist above and translate it
1-to-1. The dashboard sees the same `127.0.0.1:7171` upstream regardless
of which proxy is in front.

## Known follow-ups

- **`Content-Security-Policy` is not set here.** The dashboard's upload
  form (`web/templates/index.html`) ships inline `<script>` for the
  multipart submit helper, so a strict `default-src 'self'` would break
  uploads. When a CSP lands later, either externalize that JS into a
  file served with a `"sha256-…"` integrity hash, or fall back to a
  permissive `script-src 'self' 'unsafe-inline'` that matches today's
  behavior with no breakage. Either is fine; just don't add a strict
  policy on a Friday afternoon without testing uploads.
- **OCSP stapling** is implicit (browsers handle soft-fail). To get
  hard-fail OCSP, add `ssl_stapling on; ssl_stapling_verify on;` and make
  sure your cert chain includes a responder URL.
- **Audit log offload** — pipe `access_log` through a system journal so
  failed-auth bursts surface in your normal ops dashboard. A regex that
  triggers on `WWW-Authenticate` 401s is enough to spot brute-force
  attempts against the Basic-Auth gate.
- **Custom error pages** — `proxy_intercept_errors on;` already prevents
  uvicorn 504/500 bodies (and dev-mode tracebacks) from reaching the
  browser, but the page it serves is nginx's built-in hard-coded HTML.
  If you want a themed retry / "dashboard reloading" page instead, add
  `error_page 502 503 504 /50x.html;` plus an `internal;` location
  serving the snippet, or drop a static file at `/var/www/dashboard/50x.html`
  and reference it.
