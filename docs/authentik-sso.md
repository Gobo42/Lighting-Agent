# Authentik sign-in for the lighting UI

The lighting UI can use Authentik's **Forward auth (single application)** Proxy Provider. The browser visits the LAN nginx hostname, nginx asks Authentik's embedded outpost to authorize the request, and only then forwards it to the controller on loopback. The controller no longer asks for its own Basic-auth password in this mode. This does not change MariaDB-MCP OAuth or its `lighting:read` and `lighting:write` scopes.

This example runs nginx and the controller together on `192.0.2.10` and uses an embedded outpost at `192.0.2.20:9000`. Replace both example addresses, the `lighting.example.net` hostname and certificate paths with your own values.

If large inline avatars cause oversized response headers, create a dedicated
`ak_proxy` scope mapping for this provider that omits the `avatar` attribute.
Keep the default mapping for other applications. After a mapping change,
open `/outpost.goauthentik.io/sign_out` on the automation hostname, then sign
in again so the outpost receives a new token.

## Create the Authentik application

1. In Authentik Admin, open **Applications → Applications → New Application**. Name it **Lighting Agent** and use a distinct slug such as `lighting-agent`.
2. Select **Proxy Provider**, then **Forward auth (single application)**. Set **External host** to the exact canonical HTTPS URL, for example `https://lighting.example.net`. Leave unauthenticated paths empty; `/api/` must also be protected.
3. Bind the application to a dedicated group such as `lighting-agent-users` and add the intended users. Verify that other users are denied. This is a lighting-control application, so the provider should not grant access to every authenticated user by default.
4. Open **Applications → Outposts → authentik Embedded Outpost** and add the Lighting Agent application. Save and verify the outpost is healthy.

The application, provider, and outpost must all exist before enabling nginx forward auth. For example, the Authentik sign-in URL could be `https://auth.example.net`; nginx contacts the embedded outpost at `http://192.0.2.20:9000` on the LAN. A ping to `/outpost.goauthentik.io/ping` should return HTTP 204.

## Configure the controller

In `/etc/lighting-agent/controller.json`, set:

```json
"web_auth_mode": "authentik_proxy",
"web_listen": "127.0.0.1",
"web_allow_private_bind": false,
"web_port": 8892
```

Remove `web_credentials_file` from this configuration. The old protected web password file can be retained for rollback, but it is not read in `authentik_proxy` mode. Validate with the bundled controller's `--check` before restarting it. The controller refuses a private-network or wildcard listener in this mode. A direct connection to `192.0.2.10:8892` should fail after restart; only local nginx can reach the loopback backend.

## Configure nginx

Use [the nginx template](../deploy/nginx/lighting-agent.example.conf) in the same-host nginx site. Replace its hostname, outpost address and certificate paths with your LAN site values. Its `location /` protects the UI and every API route using `auth_request`, forwards the Authentik UID returned by the outpost, and clears client-supplied `Authorization`. The `/outpost.goauthentik.io` location must bypass `auth_request` so login and callback requests reach the outpost. Redirect alternate hostnames such as `automation` to the canonical hostname so the provider's External host matches.

The HTTPS server uses `proxy_buffer_size 32k` and `proxy_buffers 8 16k` for
ordinary responses. The Authentik outpost location uses `proxy_buffer_size
128k`, `proxy_buffers 8 32k`, and `proxy_busy_buffers_size 128k`. These
buffers accommodate larger authorization responses from older sessions.
For HTTP 500 errors, check the nginx error log for
`upstream sent too big header` and try signing out and back in before
changing the buffers.

Back up the existing controller and nginx config before the cutover. Test the candidate with `sudo nginx -t`, restart `lighting-agent.service` with the loopback config, then reload nginx. Test from a fresh browser session:

- Opening the canonical HTTPS URL should redirect to Authentik sign-in.
- After signing in with an allowed identity, the UI and `/api/state` should load without a second password prompt.
- A denied Authentik identity should not reach the UI. A request without an Authentik session to `/api/state` should redirect to sign-in.
- `http://192.0.2.10:8892/` should no longer accept LAN connections.

The backend trusts `X-authentik-uid` only on a loopback connection and only when it is one 64-character hexadecimal identifier. Nginx must **overwrite** that header with the value from the successful Authentik subrequest, never pass the browser's value through. If Authentik or the outpost is unavailable, nginx must deny access instead of bypassing authentication.

To roll back, restore the previous nginx site and controller config, then restart the controller and reload nginx. Basic mode requires `web_credentials_file` and its protected file; Authentik mode does not.

See [Authentik's forward-auth guidance](https://docs.goauthentik.io/add-secure-apps/providers/proxy/forward_auth/) and [official nginx example](https://docs.goauthentik.io/add-secure-apps/providers/proxy/server_nginx/) for the provider and proxy flow.
