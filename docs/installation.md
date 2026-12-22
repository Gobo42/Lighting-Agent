# Install the lighting controller

Build on the development host and install the resulting Linux x86_64 bundle on the MariaDB host. The deployment host does not need Python, Rust, or a compiler. The controller, MariaDB-MCP and nginx are separate services.

## 1. Build and transfer

The build host needs Python 3.13, `uv`, and a mounted writable `/build` with at least 1 GiB free. From the lighting-agent checkout:

```sh
TMPDIR=/build/tmp python3 -B deploy/package.py --release
```

The script runs tests, builds both executables, checks their versions and writes the release to `dist/`. Transfer the archive and its `.sha256` sidecar to the MariaDB host. Run the following there, adjusting the filename for your version. For a timestamped development build, omit `--release` when building.

```sh
archive=lighting-agent-v0.1-linux-x86_64.tar.gz
sha256sum -c "$archive.sha256" &&
  mkdir -m 0750 lighting-release &&
  tar -xzf "$archive" -C lighting-release &&
  cd lighting-release/lighting-agent &&
  ./bin/lighting-controller/lighting-controller --version &&
  sudo sh deploy/install.sh
```

The archive extracts to a single `lighting-agent/` directory. The installer creates the `lightingagent` system user/group, `/etc/lighting-agent`, `/etc/lighting-agent/credentials`, `/var/lib/lighting-agent`, a versioned `/opt/lighting-agent/releases/` entry, the `current` symlink, and a systemd unit. It copies initial example config and database/web/Skylora credential templates only if the live files do not exist. It neither provisions MariaDB nor starts the service. On a later upgrade, run the installer from the new archive; existing `/etc/lighting-agent` files are preserved.

## 2. Provision MariaDB

Run on the MariaDB host as an administrator. For a new lighting database, run the packaged `config/schema.sql`. For an existing **pre-solar** lighting database, back it up, stop the lighting service, and review and run `config/upgrade-solar.sql` instead. An existing solar-enabled database needs `config/upgrade-script-mode.sql` before starting a controller release that supports script modes. Back up the database and stop the service before that upgrade; the script adds `scripts.mode` and `commands.target_mode` and infers existing color scripts' modes. Before starting a controller release with per-device brightness scales, run `config/upgrade-device-settings.sql` on an existing database; it creates the `script_device_settings` table. Existing scripts keep an effective scale of `1.0`. Before starting a release that records MACs, run `config/upgrade-device-mac.sql` on an existing database; it adds the nullable `devices.mac` column. Do not run an upgrade without checking the current schema. The app uses its own database.

```sh
sudo mariadb < config/schema.sql
```

Copy `config/provision-accounts.sql.template` to a protected temporary file and replace the two placeholders with **different** random passwords. Run that file as a MariaDB administrator, then remove the temporary copy. The template creates `lightingagent` for the collector and `mcp_lighting` for MariaDB-MCP. Put the corresponding passwords in separate protected files. `CREATE USER IF NOT EXISTS` does not change an existing user's password; verify existing accounts before relying on this template for an upgrade.

### Upgrade for randomized events

For an existing installation, back up `lightingagent` and stop the controller.
Run the following command from the extracted package as a database administrator
before starting the updated controller or installing the updated MCP profile.

```sh
sudo mariadb < config/upgrade-randomization.sql
```

This adds `keyframes.randomize_minutes` with a default of zero for existing
events. A fresh install already has the column. The same table permissions
cover the new field. Restart the controller after installing the new build.
If using MariaDB-MCP, update its Lighting profile and restart MCP to expose
the window in `list_keyframes`.

## 3. Configure the controller

Edit `/etc/lighting-agent/controller.json` and the files under `/etc/lighting-agent/credentials/`. The installer initially copies three credential examples; for HS103, KP115, P100 or P135, create a `tplink.json` (or another named file) from `config/credentials/tplink.example.json` if needed. Use the local MariaDB socket path in `database.json`. In Basic mode, replace the web password placeholder with a random value of at least 24 characters. In Authentik mode, set `web_auth_mode` to `authentik_proxy`, remove `web_credentials_file`, and bind the controller to `127.0.0.1`. Do not store secrets in `controller.json` or under the release tree.

The service validates directory and file modes: `/etc/lighting-agent` and `/var/lib/lighting-agent` are `0750` with service ownership; `/etc/lighting-agent/credentials` is `0700`; `controller.json` is `0640`; credential JSON files are `0600` and owned by `lightingagent`. Edit protected files with a root editor and restore owner/mode afterward. See [configuration](configuration.md) for all keys and device examples.

Validate local configuration without connecting to MariaDB or devices:

```sh
sudo -u lightingagent /opt/lighting-agent/current/bin/lighting-controller/lighting-controller \
  --config /etc/lighting-agent/controller.json --check
```

Then start and inspect the service:

```sh
sudo systemctl enable --now lighting-agent.service
sudo systemctl status lighting-agent.service
sudo journalctl -u lighting-agent.service -n 100 --no-pager
```

Open the web UI and save scripts initially disabled. Check the device state and command outcomes before enabling unattended control. Verify each plug with a manual command before scheduling it.

For a JSON file, use the CLI `--import-script FILE` workflow in [the script guide](scripts.md). It imports only disabled scripts and reports validation or database errors. The web editor can delete a selected script after confirmation.

## 4. Authentik sign-in through LAN nginx

The UI uses `/api/...` at the site root. Give it a dedicated hostname and keep the backend on `127.0.0.1:8892` when nginx runs on the same host. Create an Authentik single-application forward-auth provider, attach it to the embedded outpost, and restrict the application to the intended user or group. Install the [nginx example](../deploy/nginx/lighting-agent.example.conf) using the site's hostname, outpost address and certificate. Nginx must authenticate both `/` and `/api/` before inserting `X-authentik-uid`; the outpost path is the only exception. The controller refuses Authentik mode on a non-loopback address.

Follow [Authentik SSO setup](authentik-sso.md) for the order of operations, verification and rollback. A successful unauthenticated request redirects to the Authentik sign-in flow. If the outpost is unavailable, access fails closed.

## 5. Optional MariaDB-MCP integration

MariaDB-MCP needs the separate `mcp_lighting` account and files under `config/mcp/`. Copy the app JSON to its `apps.d`, the connection JSON to its `connections`, and a populated `lighting.json` to its protected credentials directory. Check paths, ownership, and grants for that service, then restart MariaDB-MCP and refresh tools. Grant `SELECT` on `lightingagent.script_device_settings` to `mcp_lighting` before installing the updated profile. `lighting:read` reads state, scripts, keyframes, per-device brightness scales and saved MACs; `lighting:write` can queue bounded commands. Approve the write scope deliberately. The lighting service applies queued commands and records readback. Check the advertised scopes in OAuth metadata. Reconnect existing clients and approve the required scopes. Verify command results through readback before relying on remote control.
