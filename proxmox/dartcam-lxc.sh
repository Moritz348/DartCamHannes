#!/usr/bin/env bash
# DartCam storage server - creates a Proxmox LXC container with Tailscale and the DartCam server.
#
# Run in the Proxmox host shell (node -> Shell), as root:
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/Moritz348/DartCamHannes/main/proxmox/dartcam-lxc.sh)"
#
# Asks a few questions (Enter = default), then:
#   - downloads the newest Debian template and creates an unprivileged container (starts at boot)
#   - passes /dev/net/tun into it (needed by Tailscale)
#   - installs Python 3, the DartCam server (systemd: dartcam.service, port 8765) and Tailscale
#   - prints the server address and the access key for the game (Settings -> Server)
#
# Without questions: set the variables first, e.g.
#   CTID=120 CT_STORAGE=local-lvm DISK_GB=64 TS_AUTHKEY=tskey-auth-... bash -c "$(curl ...)"
# Update the server later (Proxmox shell):  pct exec <id> -- /usr/local/bin/dartcam-update

set -euo pipefail
REPO="${DARTCAM_REPO:-Moritz348/DartCamHannes}"
RAW="https://raw.githubusercontent.com/$REPO/main/proxmox"

c_ok=$'\e[32m'; c_info=$'\e[36m'; c_err=$'\e[31m'; c_off=$'\e[0m'
msg()  { echo -e "${c_info}==>${c_off} $*"; }
ok()   { echo -e "${c_ok}✓${c_off} $*"; }
die()  { echo -e "${c_err}✗ $*${c_off}" >&2; exit 1; }
ask()  {   # ask VAR "question" default
    local var=$1 q=$2 def=$3 ans
    if [[ -n "${!var:-}" ]]; then return; fi
    read -r -p "$q [$def]: " ans </dev/tty || true
    printf -v "$var" '%s' "${ans:-$def}"
}

[[ $EUID -eq 0 ]] || die "run this as root on the Proxmox host"
command -v pct >/dev/null || die "pct not found - this has to run on the Proxmox host, not in a container"

echo -e "\n${c_ok}DartCam storage server${c_off} - Proxmox LXC with Tailscale\n"

next_id=$(pvesh get /cluster/nextid)
def_store=$(pvesm status -content rootdir 2>/dev/null | awk 'NR>1 && $3=="active" {print $1; exit}')
def_tmpl=$(pvesm status -content vztmpl 2>/dev/null | awk 'NR>1 && $3=="active" {print $1; exit}')

ask CTID        "Container ID"                          "$next_id"
ask CT_HOSTNAME "Hostname (also the Tailscale name)"    "dartcam"
ask CT_STORAGE  "Storage for the container disk"        "${def_store:-local-lvm}"
ask TMPL_STORAGE "Storage for the template"             "${def_tmpl:-local}"
ask DISK_GB     "Disk size in GB (photos: ~1 GB / month)" "32"
ask RAM_MB      "RAM in MB"                             "512"
ask CORES       "CPU cores"                             "1"
ask BRIDGE      "Network bridge"                        "vmbr0"
ask CT_IP       "IP in your home network (dhcp, or fixed e.g. 192.168.0.50/24)" "dhcp"
if [[ "$CT_IP" != "dhcp" ]]; then
    [[ "$CT_IP" == */* ]] || CT_IP="$CT_IP/24"
    def_gw=$(ip route | awk '/^default/ {print $3; exit}')
    ask CT_GW   "Gateway (your router)"                 "${def_gw:-192.168.0.1}"
    NET0="name=eth0,bridge=$BRIDGE,ip=$CT_IP,gw=$CT_GW"
else
    NET0="name=eth0,bridge=$BRIDGE,ip=dhcp"
fi
if [[ -z "${TS_AUTHKEY+x}" ]]; then
    read -r -s -p "Tailscale auth key (Enter = log in with a link instead): " TS_AUTHKEY </dev/tty || true
    echo
fi

pct status "$CTID" &>/dev/null && die "container $CTID exists already (remove it with: pct destroy $CTID)"

# ---- template (for the CPU of this host: amd64 on normal PCs / servers, arm64 on ARM boards)
msg "Debian template"
ARCH=$(dpkg --print-architecture)
pveam update >/dev/null || true
TEMPLATE=$(pveam available --section system | awk '{print $2}' \
    | grep -E "^debian-[0-9]+-standard_.*_${ARCH}\.tar" | sort -V | tail -1)
[[ -n "$TEMPLATE" ]] || die "no Debian template for $ARCH found (pveam available --section system)"
if ! pveam list "$TMPL_STORAGE" | grep -q "$TEMPLATE"; then
    pveam download "$TMPL_STORAGE" "$TEMPLATE" >/dev/null
fi
ok "$TEMPLATE"

# ---- container
msg "Creating container $CTID ($CT_HOSTNAME)"
pct create "$CTID" "$TMPL_STORAGE:vztmpl/$TEMPLATE" \
    --hostname "$CT_HOSTNAME" --cores "$CORES" --memory "$RAM_MB" --swap 512 \
    --rootfs "$CT_STORAGE:$DISK_GB" --net0 "$NET0" \
    --unprivileged 1 --features nesting=1 --onboot 1 --tags dartcam \
    --description "DartCam storage server - games + photos. https://github.com/$REPO" >/dev/null
modprobe tun 2>/dev/null || true
TS_USERSPACE=""
if [[ -c /dev/net/tun ]]; then                 # Tailscale needs /dev/net/tun in the container
    cat >>"/etc/pve/lxc/$CTID.conf" <<'EOF'
lxc.cgroup2.devices.allow: c 10:200 rwm
lxc.mount.entry: /dev/net/tun dev/net/tun none bind,create=file
EOF
else
    echo "${c_err}!${c_off} /dev/net/tun is missing on this host - Tailscale runs in userspace mode"
    TS_USERSPACE=1
fi
if ! pct start "$CTID"; then
    echo -e "\n${c_err}The container does not start. Details:${c_off}"
    pct start "$CTID" --debug 2>&1 | tail -30 || true
    die "container $CTID was created but does not start - send this output. Remove it with: pct destroy $CTID"
fi
msg "Waiting for the network"
for _ in $(seq 60); do
    pct exec "$CTID" -- getent hosts deb.debian.org &>/dev/null && break
    sleep 1
done
pct exec "$CTID" -- getent hosts deb.debian.org &>/dev/null || die "the container has no internet (DHCP on $BRIDGE?)"
ok "container running"

# ---- inside the container
SETUP=$(mktemp)
cat >"$SETUP" <<'INNER'
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
echo "==> packages"
apt-get update -qq
apt-get install -y -qq curl ca-certificates python3 >/dev/null

echo "==> DartCam server"
id dartcam &>/dev/null || useradd --system --home /opt/dartcam --shell /usr/sbin/nologin dartcam
mkdir -p /opt/dartcam/data /opt/dartcam/update /etc/dartcam
curl -fsSL "$RAW/dartcam_server.py" -o /opt/dartcam/dartcam_server.py
chown -R dartcam:dartcam /opt/dartcam
if [[ ! -f /etc/dartcam/server.env ]]; then
    TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
    printf 'DARTCAM_TOKEN=%s\nDARTCAM_DATA=/opt/dartcam/data\nDARTCAM_PORT=8765\nDARTCAM_REPO=%s\n' \
        "$TOKEN" "$REPO" >/etc/dartcam/server.env
    chmod 600 /etc/dartcam/server.env
fi
cat >/etc/systemd/system/dartcam.service <<'EOF'
[Unit]
Description=DartCam storage server (games + photos)
After=network-online.target
Wants=network-online.target

[Service]
User=dartcam
EnvironmentFile=/etc/dartcam/server.env
ExecStart=/usr/bin/python3 /opt/dartcam/dartcam_server.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
cat >/usr/local/bin/dartcam-update <<EOF
#!/bin/sh
# newest DartCam server from GitHub, then restart
set -e
curl -fsSL "$RAW/dartcam_server.py" -o /opt/dartcam/dartcam_server.py.new
mv /opt/dartcam/dartcam_server.py.new /opt/dartcam/dartcam_server.py
chown dartcam:dartcam /opt/dartcam/dartcam_server.py
systemctl restart dartcam
echo "DartCam server updated"
EOF
chmod +x /usr/local/bin/dartcam-update
systemctl daemon-reload
systemctl enable --now dartcam >/dev/null 2>&1

echo "==> Tailscale"
curl -fsSL https://tailscale.com/install.sh | sh >/dev/null
if [[ -n "${TS_USERSPACE:-}" ]]; then          # no /dev/net/tun: Tailscale without a tun device
    sed -i 's/^FLAGS=.*/FLAGS="--tun=userspace-networking"/' /etc/default/tailscaled
fi
systemctl enable tailscaled >/dev/null 2>&1
systemctl restart tailscaled
if [[ -n "${TS_AUTHKEY:-}" ]]; then
    tailscale up --authkey="$TS_AUTHKEY" --hostname="$CT_HOSTNAME"
else
    echo "Open the link below and log in to add this container to your Tailscale network:"
    tailscale up --hostname="$CT_HOSTNAME"
fi
INNER
pct push "$CTID" "$SETUP" /root/dartcam-setup.sh
rm -f "$SETUP"
pct exec "$CTID" -- env RAW="$RAW" REPO="$REPO" CT_HOSTNAME="$CT_HOSTNAME" TS_AUTHKEY="${TS_AUTHKEY:-}" \
    TS_USERSPACE="$TS_USERSPACE" bash /root/dartcam-setup.sh
pct exec "$CTID" -- rm -f /root/dartcam-setup.sh

# ---- result
TOKEN=$(pct exec "$CTID" -- sh -c '. /etc/dartcam/server.env; echo "$DARTCAM_TOKEN"')
TS_IP=$(pct exec "$CTID" -- tailscale ip -4 2>/dev/null | head -1 || true)
LAN_IP=$(pct exec "$CTID" -- hostname -I | awk '{print $1}')
pct exec "$CTID" -- systemctl is-active --quiet dartcam || die "dartcam.service does not run (pct enter $CTID; journalctl -u dartcam)"

cat <<EOF

${c_ok}DartCam storage server is ready${c_off}  (container $CTID, $CT_HOSTNAME)

  In the game: Settings -> Server (Proxmox) - copy these two lines:
    Address(es):  $CT_HOSTNAME, ${TS_IP:+$TS_IP, }$LAN_IP
    Access key:   $TOKEN

  ($CT_HOSTNAME / ${TS_IP:-the 100.x IP} = over Tailscale from anywhere, $LAN_IP = at home;
   the game uses whichever answers. Game updates for the PCs now come from this server too.)

  Data:     /opt/dartcam/data/<pc name>/  (history.db, versions/, throwlog/)
  Logs:     pct exec $CTID -- journalctl -u dartcam -f
  Update:   pct exec $CTID -- /usr/local/bin/dartcam-update
  Key again: pct exec $CTID -- cat /etc/dartcam/server.env
EOF
