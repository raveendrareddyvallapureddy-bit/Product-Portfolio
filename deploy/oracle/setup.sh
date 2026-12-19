#!/usr/bin/env bash
# One-time setup of ReguRadar India on a fresh Ubuntu server, such as an Oracle Cloud Always Free
# Ampere A1 instance. Run it as:  sudo bash setup.sh
# Safe to run again: it keeps existing settings and data.
#
# Unattended (Oracle's "Initialization script" box, see startup-script.sh): set RR_ADMIN_EMAIL and
# RR_ADMIN_PASSWORD, and optionally RR_ANTHROPIC_API_KEY and RR_HOST, and nothing is asked.
set -euo pipefail

REPO="https://github.com/raveendrareddyvallapureddy-bit/Product-Portfolio.git"
DIR=/opt/products
DATA_ROOT=/srv/products
HERE_REL=deploy/oracle

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
die() { printf '\n\033[31m%s\033[0m\n' "$*" >&2; exit 1; }
ask() { local v; read -r -p "$1" v </dev/tty; printf '%s' "$v"; }
ask_secret() { local v; read -r -s -p "$1" v </dev/tty; echo >/dev/tty; printf '%s' "$v"; }

[[ $EUID -eq 0 ]] || die "Run it with sudo:  sudo bash setup.sh"
command -v apt-get >/dev/null || die "This script is for Ubuntu (apt). Use the Canonical Ubuntu 24.04 image."

say "Installing Docker, git and the firewall tools (2 to 4 minutes)"
export DEBIAN_FRONTEND=noninteractive
echo "iptables-persistent iptables-persistent/autosave_v4 boolean false" | debconf-set-selections
echo "iptables-persistent iptables-persistent/autosave_v6 boolean false" | debconf-set-selections
# On a brand-new server the system may still be installing its own updates: wait for it.
APT=(apt-get -o DPkg::Lock::Timeout=900)
"${APT[@]}" update -y -q
"${APT[@]}" install -y -q ca-certificates curl git openssl docker.io docker-compose-v2 iptables-persistent >/dev/null
systemctl enable --now docker >/dev/null

# Small servers (the 1 GB AMD micro shape) need swap for the first build.
if (( $(awk '/MemTotal/ {print $2}' /proc/meminfo) < 3000000 )) && [[ -z $(swapon --show --noheadings) ]]; then
  say "Adding 2 GB of swap (small server)"
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
fi

say "Opening ports 80 and 443 on the server's own firewall"
# Oracle's Ubuntu images reject everything except SSH. Add web traffic just after the SSH rule,
# both now and in the saved rules, without saving Docker's own rules into the file.
for rule in "-p tcp -m state --state NEW -m tcp --dport 80 -j ACCEPT" \
            "-p tcp -m state --state NEW -m tcp --dport 443 -j ACCEPT" \
            "-p udp -m udp --dport 443 -j ACCEPT"; do
  # shellcheck disable=SC2086
  iptables -C INPUT $rule 2>/dev/null || iptables -I INPUT 1 $rule
  if [[ -f /etc/iptables/rules.v4 ]] && ! grep -qF -- "-A INPUT $rule" /etc/iptables/rules.v4; then
    if grep -q -- "--dport 22 -j ACCEPT" /etc/iptables/rules.v4; then
      sed -i "0,/--dport 22 -j ACCEPT/s//&\n-A INPUT $rule/" /etc/iptables/rules.v4
    fi
  fi
done

say "Getting the code"
if [[ -d $DIR/.git ]]; then
  git -C "$DIR" pull --ff-only -q
else
  git clone -q --depth 1 --filter=blob:none --sparse "$REPO" "$DIR"
  git -C "$DIR" sparse-checkout set apps deploy
fi
cd "$DIR/$HERE_REL"

ENV_FILE="$DIR/$HERE_REL/.env"
if [[ -f $ENV_FILE ]]; then
  say "Keeping the settings from the earlier setup ($ENV_FILE)"
else
  UNATTENDED=""
  [[ -n ${RR_ADMIN_EMAIL:-} || -n ${RR_ADMIN_PASSWORD:-} ]] && UNATTENDED=1
  if [[ -n $UNATTENDED ]]; then say "Using the settings from the startup script"; else say "A few questions"; fi
  IP="$(curl -4 -fsS --max-time 10 https://api.ipify.org || curl -4 -fsS --max-time 10 https://ifconfig.me || true)"
  [[ -n $IP ]] || die "Couldn't find this server's public IP address. Check that the instance has a public IPv4 address."
  DEFAULT_HOST="reguradar.${IP//./-}.sslip.io"
  echo "This server's public address is $IP."
  if [[ -n $UNATTENDED ]]; then
    HOST="${RR_HOST:-$DEFAULT_HOST}"
  else
    echo "Without a domain of your own, ReguRadar can use $DEFAULT_HOST (free, works at once)."
    HOST="$(ask "Web address for ReguRadar [$DEFAULT_HOST]: ")"
    HOST="${HOST:-$DEFAULT_HOST}"
  fi
  HOST="${HOST#https://}"; HOST="${HOST#http://}"; HOST="${HOST%%/*}"

  if [[ -n $UNATTENDED ]]; then
    EMAIL="${RR_ADMIN_EMAIL:-}"; PASS="${RR_ADMIN_PASSWORD:-}"; KEY="${RR_ANTHROPIC_API_KEY:-}"
    [[ $EMAIL == *@*.* ]] || die "RR_ADMIN_EMAIL in the startup script isn't an email address."
    [[ $PASS != "TYPE-YOUR-PASSWORD-HERE" ]] || die "The startup script still has the sample password. Create the server again with your own."
    if (( ${#PASS} < 12 )) || [[ ! $PASS =~ [A-Z] || ! $PASS =~ [a-z] || ! $PASS =~ [0-9] || $PASS == *"'"* ]]; then
      die "The admin password in the startup script needs 12+ characters, upper and lower case and a number, and no ' character."
    fi
    [[ $KEY != *"'"* ]] || die "The Anthropic key in the startup script contains a ' character, which isn't right."
  else
  EMAIL="$(ask "Your email, for the admin account: ")"
  [[ $EMAIL == *@*.* ]] || die "That doesn't look like an email address. Run the script again."
  while :; do
    PASS="$(ask_secret "Admin password (12+ characters, upper and lower case and a number): ")"
    PASS2="$(ask_secret "Same password again: ")"
    if [[ $PASS != "$PASS2" ]]; then echo "They don't match. Try again."; continue; fi
    if (( ${#PASS} < 12 )) || [[ ! $PASS =~ [A-Z] || ! $PASS =~ [a-z] || ! $PASS =~ [0-9] ]]; then
      echo "Use at least 12 characters, with upper and lower case letters and a number."; continue
    fi
    if [[ $PASS == *"'"* ]]; then echo "Leave out the ' character. Try again."; continue; fi
    break
  done
  KEY="$(ask_secret "Anthropic API key for answers (press Enter to skip; search works without it): ")"
  [[ $KEY != *"'"* ]] || die "That key contains a ' character, which isn't right. Run the script again."
  fi

  umask 077
  cat >"$ENV_FILE" <<ENV
REGURADAR_HOST='$HOST'
DATA_ROOT='$DATA_ROOT'
ADMIN_EMAIL='$EMAIL'
ADMIN_PASSWORD='$PASS'
SECRET_KEY='$(openssl rand -base64 48 | tr -d '\n')'
ANTHROPIC_API_KEY='$KEY'
ANTHROPIC_MODEL='claude-sonnet-5-5'
DAILY_ASK_LIMIT='25'
ENV
  umask 022
fi
# shellcheck disable=SC1090
HOST="$(. "$ENV_FILE" && printf '%s' "$REGURADAR_HOST")"

mkdir -p "$DATA_ROOT/reguradar/backups"
chown -R 10001:10001 "$DATA_ROOT/reguradar"

say "Building and starting ReguRadar (the first build takes a few minutes)"
docker compose --env-file "$ENV_FILE" up -d --build

printf 'Waiting for the app'
for _ in $(seq 1 60); do
  if docker compose --env-file "$ENV_FILE" exec -T reguradar python -c \
      "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" >/dev/null 2>&1; then
    echo " ready."; break
  fi
  printf '.'; sleep 3
done

# The admin password is only needed once, to create the account. Don't keep it on disk.
if grep -q "^ADMIN_PASSWORD='.\+'" "$ENV_FILE"; then
  sed -i "s/^ADMIN_PASSWORD=.*/ADMIN_PASSWORD=''/" "$ENV_FILE"
  docker compose --env-file "$ENV_FILE" up -d >/dev/null
fi

say "Nightly backup (02:30 India time, kept for 14 days)"
cat >/etc/cron.d/reguradar-backup <<CRON
30 21 * * * root DATA_ROOT=$DATA_ROOT $DIR/$HERE_REL/backup.sh >>/var/log/reguradar-backup.log 2>&1
CRON
chmod 644 /etc/cron.d/reguradar-backup

say "Getting the HTTPS certificate for $HOST"
ok=""
for _ in $(seq 1 40); do
  if curl -fsS --max-time 5 "https://$HOST/healthz" >/dev/null 2>&1; then ok=1; break; fi
  sleep 3
done

if [[ -n $ok ]]; then
  say "Done. ReguRadar India is live at https://$HOST"
  echo "Sign in with the admin email you gave. To update later:  sudo $DIR/$HERE_REL/update.sh"
else
  say "The app is running, but https://$HOST isn't reachable from the internet yet."
  echo "Most likely the Oracle network isn't letting web traffic in. In the Oracle console, open the instance,"
  echo "click its subnet, then Default Security List, and add two ingress rules: source 0.0.0.0/0, TCP,"
  echo "destination port 80, and the same for 443. The certificate is then fetched on its own within minutes."
  echo "Certificate log:  sudo docker compose -f $DIR/$HERE_REL/docker-compose.yml logs caddy | tail -30"
fi
