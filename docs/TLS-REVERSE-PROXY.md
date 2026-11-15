# TLS and reverse-proxy runbook

**Audience:** operators exposing the Benchy console beyond loopback.
**Default:** Benchy binds `127.0.0.1:8787` and is local-open. That default is
the only supported mode without a proxy. This runbook is the supported way to
put it behind TLS.

> The API has a single-operator shared token, not multi-user RBAC. Terminate TLS
> at the proxy, keep the API on loopback, and do not add a second public hop.

---

## 1. What you need

- A DNS name (e.g. `benchy.example.com`) and a certificate (Let's Encrypt or
  your CA).
- A reverse proxy: nginx ≥ 1.24 or Caddy ≥ 2.7. Examples below.
- A random token, generated on the host and never committed:

  ```bash
  python -c 'import secrets; print(secrets.token_urlsafe(32))'
  ```

- `BENCHY_HOME` on a filesystem only the service user can read.

---

## 2. Configure Benchy

Environment for the service (systemd `EnvironmentFile`, container env, or your
process supervisor):

```bash
BENCHY_HOME=/var/lib/benchy
BENCHY_HOST=127.0.0.1
BENCHY_PORT=8787
BENCHY_RUNTIME=docker
BENCHY_AUTH_TOKEN=<the generated token>
BENCHY_PUBLIC_URL=https://benchy.example.com
BENCHY_TRUST_PROXY_HEADERS=1
BENCHY_ALLOWED_ORIGINS=https://benchy.example.com
```

Why each one:

| Variable | Why |
|---|---|
| `BENCHY_HOST=127.0.0.1` | The proxy is the only listener on the public interface. Never bind `0.0.0.0` on a host with a public NIC. |
| `BENCHY_AUTH_TOKEN` | Turns on enforcement for every API route except health/docs. Without it the API is local-open. |
| `BENCHY_PUBLIC_URL` | Links, report URLs, and `benchy dashboard` advertise the TLS origin instead of loopback. |
| `BENCHY_TRUST_PROXY_HEADERS=1` | Makes the rate limiter key on the first `X-Forwarded-For` hop. Enable **only** if the proxy overwrites the header (both examples do). |
| `BENCHY_ALLOWED_ORIGINS` | The console's own origin for unsafe requests. Without it, same-host `Origin` already passes; this is explicit when the public host differs from the upstream `Host`. |
| `BENCHY_RUNTIME=docker` | Untrusted harnesses need the isolated runtime. `process` is not a security boundary. |

Optional tuning:

```bash
BENCHY_API_RATE_PER_MIN=300
BENCHY_API_RATE_BURST=60
BENCHY_CSRF_ENABLED=1
BENCHY_SESSION_SECRET=<separate random value, if you add cookie sessions>
```

Health checks are exempt from the rate limit so an uptime monitor does not
consume the operator's bucket.

---

## 3. systemd unit (example)

```ini
[Unit]
Description=Benchy
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
User=benchy
Group=benchy
EnvironmentFile=/etc/benchy/benchy.env
ExecStart=/opt/benchy/.venv/bin/benchy up
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/var/lib/benchy
# The Docker socket is needed only for the Docker runtime.
SupplementaryGroups=docker

[Install]
WantedBy=multi-user.target
```

`/etc/benchy/benchy.env` must be `0600` and owned by `root:benchy`:

```bash
sudo install -m 0600 -o root -g benchy /dev/null /etc/benchy/benchy.env
```

---

## 4. nginx

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 443 ssl http2;
    server_name benchy.example.com;

    ssl_certificate     /etc/letsencrypt/live/benchy.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/benchy.example.com/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header X-Content-Type-Options nosniff always;

    client_max_body_size 64m;

    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_http_version 1.1;

        # Overwrite, never append, so a client cannot spoof its bucket key.
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto https;

        # Server-sent events (live run console).
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}

server {
    listen 80;
    server_name benchy.example.com;
    return 301 https://$host$request_uri;
}
```

Notes:

- `proxy_set_header X-Forwarded-For $remote_addr` replaces the client value.
  If you use a CDN in front, configure real-IP handling deliberately and do not
  enable `BENCHY_TRUST_PROXY_HEADERS` until the chain is fixed.
- `proxy_buffering off` is required for SSE; without it the run console appears
  frozen until a buffer flushes.
- Do not add `proxy_pass` to `/api/v1/health` on a different port; health is
  part of the same app.

---

## 5. Caddy

```caddyfile
benchy.example.com {
    encode zstd gzip
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options nosniff
    }
    reverse_proxy 127.0.0.1:8787 {
        header_up Host {host}
        header_up X-Forwarded-For {remote_host}
        header_up X-Forwarded-Proto {scheme}
        flush_interval -1
    }
}
```

Caddy obtains and renews certificates automatically. `flush_interval -1` is
Caddy's SSE-friendly setting.

---

## 6. Verify the deployment

Run these from a machine that is **not** the host, replacing the token:

```bash
# 1. TLS and redirect
curl -sSI http://benchy.example.com/ | head -n 1        # 301
curl -sSI https://benchy.example.com/ | grep -i strict-transport

# 2. Health is public and does not reveal the token
curl -sS https://benchy.example.com/api/v1/health | jq '{status,product}'

# 3. API requires the token
curl -sS -o /dev/null -w '%{http_code}\n' https://benchy.example.com/api/v1/runs
# 403
curl -sS -H "Authorization: Bearer $TOKEN" \
  https://benchy.example.com/api/v1/runs | jq '.items | length'

# 4. Security headers
curl -sSI https://benchy.example.com/ | grep -Ei 'content-security-policy|x-frame-options|referrer-policy'

# 5. A cross-site mutation is rejected
curl -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer $TOKEN" -H 'Origin: https://evil.example' \
  -H 'Content-Type: application/json' \
  -d '{"repo_url":"fixture://demo-harness"}' \
  https://benchy.example.com/api/v1/sources
# 403

# 6. The port is not directly reachable
curl -sS --max-time 3 http://<host-ip>:8787/api/v1/health || echo "blocked (good)"
```

Also confirm:

- `sudo ss -ltnp | grep 8787` shows `127.0.0.1:8787`, not `0.0.0.0`.
- `curl https://benchy.example.com/api/v1/settings` (with token) reports
  `"telemetry": {"enabled": false, "exporter": "none"}` on a default install.
- The run console's live timeline updates while a run is active (SSE path).

---

## 7. Rotation and incident response

**Rotate the API token**

1. Generate a new token.
2. Update the environment file.
3. Restart the service (`systemctl restart benchy`).
4. Update the operator's client/bookmark; old tokens return `403` immediately.

**Suspected token leak**

1. Rotate as above.
2. Check the reverse-proxy access log for the exposed interval.
3. Review `/api/v1/events` and `BENCHY_HOME/audit/auth.jsonl` for unexpected
   auth changes.
4. Check `BENCHY_HOME` permissions and any `secret-file://` files (`0600`).
5. If model spend is a concern, rotate the provider key at the provider and
   update the reference; Benchy never stores the value.

**TLS expiry**

Use the proxy's renewal timer (`certbot renew` or Caddy's automatic renewal).
Renewal does not require restarting Benchy because TLS terminates at the proxy.

---

## 8. What this does not fix

- Multi-user authorization. The token is one shared operator secret.
- A compromised host user: they can read `BENCHY_HOME` and the environment.
- Agent egress to arbitrary routable hosts when the Docker bridge routes
  traffic; destination filtering is modeled and audited, not host-NAT
  enforced. Verifier containers remain `--network none`.
- The `process` runtime. Do not use it for untrusted code on a public host.

See [`../SECURITY.md`](../SECURITY.md) for the full baseline and disclosure
path, and [`KEY-STORAGE.md`](KEY-STORAGE.md) for key handling.
