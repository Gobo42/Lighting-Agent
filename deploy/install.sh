#!/bin/sh
set -eu

# Run from inside an extracted lighting-agent distribution as root.
if [ "$(id -u)" -ne 0 ]; then
  echo "Run as root on the deployment host" >&2
  exit 1
fi
base=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
if [ "$(basename -- "$base")" != lighting-agent ] || [ ! -x "$base/bin/lighting-controller/lighting-controller" ]; then
  echo "Expected the extracted lighting-agent distribution" >&2
  exit 1
fi
if ! getent group lightingagent >/dev/null; then
  groupadd --system lightingagent
fi
if ! id lightingagent >/dev/null 2>&1; then
  useradd --system --gid lightingagent --home-dir /var/lib/lighting-agent --shell /usr/sbin/nologin lightingagent
fi
install -d -m 0750 -o root -g lightingagent /opt/lighting-agent /opt/lighting-agent/releases
install -d -m 0750 -o lightingagent -g lightingagent /etc/lighting-agent /var/lib/lighting-agent
install -d -m 0700 -o lightingagent -g lightingagent /etc/lighting-agent/credentials
release=$(date -u +%Y%m%dT%H%M%SZ)-$$
target=/opt/lighting-agent/releases/$release
install -d -m 0750 -o root -g lightingagent "$target"
cp -a "$base/bin" "$base/config" "$base/docs" "$base/README.md" "$base/VERSION" "$base/LICENSE" "$target/"
chown -R root:lightingagent "$target"
if [ ! -e /etc/lighting-agent/controller.json ]; then
  install -m 0640 -o lightingagent -g lightingagent "$base/config/controller.example.json" /etc/lighting-agent/controller.json
fi
for name in database web skylora; do
  if [ ! -e "/etc/lighting-agent/credentials/$name.json" ]; then
    install -m 0600 -o lightingagent -g lightingagent "$base/config/credentials/$name.example.json" "/etc/lighting-agent/credentials/$name.json"
  fi
done
ln -s "$target" /opt/lighting-agent/current.next
mv -Tf /opt/lighting-agent/current.next /opt/lighting-agent/current
install -m 0644 -o root -g root "$base/deploy/lighting-agent.service" /etc/systemd/system/lighting-agent.service
systemctl daemon-reload
echo "Installed $target. Edit /etc/lighting-agent/controller.json and protected credentials, provision MariaDB, then enable/start lighting-agent.service."
