#!/usr/bin/env bash
# First installation only. Build and exercise the sandbox before requesting sudo.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 022
node=threaddock-render
conf=/etc/threaddock-node
entry=/usr/local/libexec/threaddock-render-node.py
unit=threaddock-render-node.service
root=/usr/local/lib/threaddock-public

if [[ $EUID == 0 ]]; then
    echo 'Запустите без sudo. Скрипт запросит права только для установки.' >&2
    exit 1
fi
if [[ ${1:-} == --connect ]]; then
    [[ $# == 4 || $# == 5 ]] || { echo 'Нужны адрес VPS, пользователь, файл открытого ключа хоста и при необходимости порт.' >&2; exit 1; }
    host=$2
    login=$3
    port=${5:-22}
    [[ $host =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ && $login =~ ^[a-z_][a-z0-9_-]*$ && $port =~ ^[1-9][0-9]{0,4}$ && $port -le 65535 ]]
    read -r type key _ < "$4"
    [[ $type == ssh-ed25519 && $key =~ ^[a-zA-Z0-9+/]+=*$ ]]
    printf '%s %s\n' "$type" "$key" | ssh-keygen -l -f -
    sudo test -f "$conf/id_ed25519"
    sudo test ! -e "$conf/ssh_config"
    printf 'render %s %s\n' "$type" "$key" | sudo install -m644 /dev/stdin "$conf/known_hosts"
    sudo install -m644 /dev/stdin "$conf/ssh_config" <<EOF
Host render
  HostName $host
  User $login
  Port $port
  HostKeyAlias render
  HostKeyAlgorithms ssh-ed25519
  UserKnownHostsFile $conf/known_hosts
  GlobalKnownHostsFile /dev/null
  UpdateHostKeys no
  IdentityFile $conf/id_ed25519
  PasswordAuthentication no
  KbdInteractiveAuthentication no
EOF
    sudo -u "$node" /usr/bin/python3 -I -B "$entry" --check
    sudo systemctl enable --now "$unit"
    exit
fi
[[ $# == 0 || ( $# == 1 && $1 == --check ) ]] || exit 2
for tool in systemd-sysusers systemctl bwrap ssh ssh-keygen ffmpeg ffprobe nvidia-smi; do
    [[ -x /usr/bin/$tool ]] || { echo "Не установлен $tool" >&2; exit 1; }
done
command -v deno >/dev/null
command -v uv >/dev/null
/usr/bin/nvidia-smi --query-gpu=name --format=csv,noheader
/usr/bin/ffmpeg -hide_banner -encoders 2>/dev/null | grep -w h264_nvenc
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
stage=$work/package
bash ops/stage-render-node.sh "$stage"
# Emulate the final path without installing files or using host credentials.
bwrap --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib /lib64 \
    --symlink usr/bin /bin --dev /dev --proc /proc --tmpfs /tmp \
    --dev-bind /dev/nvidia0 /dev/nvidia0 --dev-bind /dev/nvidiactl /dev/nvidiactl \
    --dev-bind /dev/nvidia-uvm /dev/nvidia-uvm \
    --ro-bind /sys/module /sys/module --ro-bind /etc/ssl/certs /etc/ssl/certs \
    --ro-bind /etc/ca-certificates /etc/ca-certificates --tmpfs /usr/local \
    --ro-bind "$stage/usr/local" /usr/local --chdir /tmp --clearenv \
    --setenv PATH /usr/bin /usr/bin/python3 -I -B "$entry" --check
if [[ ${1:-} == --check ]]; then exit 0; fi
sysusers=/usr/lib/sysusers.d/threaddock-render.conf
for path in "$root" "$entry" "$sysusers" "/etc/systemd/system/$unit" "$conf"; do
    if [[ -e "$path" || -L "$path" ]]; then echo "Уже существует $path" >&2; exit 1; fi
done
if getent passwd "$node" >/dev/null || getent group "$node" >/dev/null; then
    echo 'Проверьте существующую учётную запись службы.' >&2
    exit 1
fi
sudo install -Dm644 "$stage$sysusers" "$sysusers"
sudo systemd-sysusers "$sysusers"
[[ -d /usr/local/lib ]] || sudo install -d -m755 /usr/local/lib
sudo cp -a --no-preserve=ownership "$stage$root" "$root"
sudo install -Dm644 "$stage$entry" "$entry"
sudo install -Dm644 "$stage/etc/systemd/system/$unit" "/etc/systemd/system/$unit"
sudo systemctl daemon-reload
sudo -u "$node" /usr/bin/python3 -I -B "$entry" --check
sudo install -d -m750 -g "$node" "$conf"
sudo ssh-keygen -q -t ed25519 -N '' -C threaddock-render -f "$conf/id_ed25519"
sudo chown "$node:$node" "$conf/id_ed25519"
echo 'Служба установлена и остановлена. Открытый ключ для отдельной учётной записи VPS'
sudo cat "$conf/id_ed25519.pub"
