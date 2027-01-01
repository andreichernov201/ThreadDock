#!/usr/bin/env bash
# VPS, root. Provision only the dedicated Unix bridge, not a deployment or key.
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Требуются права root на VPS.' >&2; exit 1; }
gid=35062
group=threaddock-bridge
account=threaddock-node
targets=/etc/ssh/threaddock-public-nodes
mode=${1:-}
if [[ "$mode" != --install || $# != 2 ]]; then echo 'Использование: --install /путь/к/открытому-ключу-ПК.pub'; exit 2; fi
read -r type key _ < "$2"
[[ $type == ssh-ed25519 && $key =~ ^[a-zA-Z0-9+/]+=*$ ]]
printf '%s %s\n' "$type" "$key" | ssh-keygen -l -f -
[[ -x /usr/bin/socat && -x /usr/sbin/sshd ]]
if ! getent group "$group" >/dev/null; then groupadd -g "$gid" --system "$group"; fi
[[ $(getent group "$group" | cut -d: -f3) == "$gid" ]]
if ! getent passwd "$account" >/dev/null; then
    useradd --system --password '*' --no-create-home --home-dir /nonexistent --shell /bin/sh --gid "$group" "$account"
fi
[[ $(id -G "$account") == "$gid" && $(getent passwd "$account" | cut -d: -f6-7) == /nonexistent:/bin/sh ]]
members=$(getent group "$group" | cut -d: -f4)
[[ -z $members || $members == "$account" ]]
[[ $(getent passwd | awk -F: -v id="$gid" -v user="$account" '$4 == id && $1 != user { print $1 }') == "" ]]
umask 022
# Keep Docker's media socket and the bridge on different mounts/groups. Recreate
# this one directory after boot; it contains no keys or application data.
printf 'd /run/threaddock-render-bridge 2750 10002 %s -\n' "$gid" | install -m644 /dev/stdin /etc/tmpfiles.d/threaddock-render-bridge.conf
systemd-tmpfiles --create /etc/tmpfiles.d/threaddock-render-bridge.conf
install -d -m755 -o root -g root "$targets"
if [[ -f "$targets/$account" ]]; then
    # Re-running setup must never replace a different authorized key silently.
    grep -Fxq "restrict,command=\"/usr/bin/socat STDIO UNIX-CONNECT:/run/threaddock-render-bridge/render.sock\" $type $key" "$targets/$account"
else
    printf 'restrict,command="/usr/bin/socat STDIO UNIX-CONNECT:/run/threaddock-render-bridge/render.sock" %s %s\n' "$type" "$key" | install -m644 /dev/stdin "$targets/$account"
fi
snippet=/etc/ssh/sshd_config.d/60-threaddock-render.conf
tmp=$(mktemp); trap 'rm -f -- "$tmp"' EXIT
cat > "$tmp" <<EOF
Match User $account
    AuthorizedKeysFile $targets/%u
    AuthenticationMethods publickey
    ForceCommand /usr/bin/socat STDIO UNIX-CONNECT:/run/threaddock-render-bridge/render.sock
    DisableForwarding yes
    PermitTTY no
    PermitUserRC no
    PasswordAuthentication no
    KbdInteractiveAuthentication no
Match all
EOF
if [[ -e "$snippet" ]]; then cmp -s "$snippet" "$tmp"; else install -m644 "$tmp" "$snippet"; fi
/usr/sbin/sshd -t
effective=$(/usr/sbin/sshd -T -C "user=$account,host=localhost,addr=127.0.0.1")
for line in "forcecommand /usr/bin/socat STDIO UNIX-CONNECT:/run/threaddock-render-bridge/render.sock" \
    "authorizedkeysfile $targets/%u" "disableforwarding yes" "permittty no" "authenticationmethods publickey"; do
    grep -Fxiq "$line" <<<"$effective" || { echo 'Проверьте Include и порядок Match в sshd_config.' >&2; exit 1; }
done
# SSH service name depends on distribution. No restart of an operator session.
/usr/bin/systemctl reload sshd.service || /usr/bin/systemctl reload ssh.service
echo 'Мост подготовлен. Ключ открывает только render.sock.'
