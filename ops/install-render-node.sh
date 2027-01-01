#!/usr/bin/env bash
# CachyOS operator. Packages are immutable; updates never replace the SSH identity.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 022
node=threaddock-render
conf=/etc/threaddock-node
base=/usr/local/lib/threaddock-node
entry=$base/current/node.py
unit=threaddock-render-node.service
unitpath=/etc/systemd/system/$unit
sysusers=/usr/lib/sysusers.d/threaddock-render.conf

[[ $EUID != 0 ]] || { echo 'Запустите от обычного пользователя.' >&2; exit 1; }

# Only swap links inside the package registry. Pending names are unique.
link_version() {
    local name=$1 ref=$2
    [[ "$ref" =~ ^releases/[0-9a-f]{40}$ ]]
    sudo test -f "$base/$ref/COMMIT"
    sudo ln -s "$ref" "$base/.$name.$$"
    sudo mv -Tf "$base/.$name.$$" "$base/$name"
}

check_release() {
    local ref=$1
    [[ "$ref" =~ ^releases/[0-9a-f]{40}$ && $(cat "$base/$ref/COMMIT") == "${ref#releases/}" ]]
    ( cd "$base/$ref"; sha256sum --strict --status -c SHA256SUMS )
}

case "${1:-}" in
    --status)
        systemctl show "$unit" -p ActiveState -p UnitFileState -p ActiveEnterTimestamp -p MainPID -p MemoryCurrent -p TasksCurrent -p CPUUsageNSec
        /usr/bin/nvidia-smi --query-gpu=memory.used,utilization.gpu,utilization.encoder,utilization.decoder --format=csv
        exit ;;
    --pause) sudo systemctl stop "$unit"; exit ;;
    --resume) sudo systemctl start "$unit"; exit ;;
    --uninstall)
        [[ $# == 1 && -L "$base/current" ]]
        check_release "$(readlink "$base/current")"
        sudo systemctl disable --now "$unit"
        [[ -L "$unitpath" && $(readlink "$unitpath") == "$base/current/$unit" ]]
        sudo rm -- "$unitpath"
        sudo rm -r -- "$base"
        sudo systemctl daemon-reload
        echo 'Служба удалена. Закрытый ключ и настройки сохранены в /etc/threaddock-node.'
        exit ;;
    --rollback)
        [[ $# == 1 ]]
        old=$(readlink "$base/current"); previous=$(readlink "$base/previous" || :)
        if [[ -z "$previous" && -f "$unitpath.pre-versioned" ]]; then
            active=0; if systemctl is-active --quiet "$unit"; then active=1; sudo systemctl stop "$unit"; fi
            sudo cp -T --remove-destination "$unitpath.pre-versioned" "$unitpath"
            sudo systemctl daemon-reload; if (( active )); then sudo systemctl start "$unit"; fi
            exit
        fi
        [[ -n "$previous" ]] || { echo 'Предыдущей установки нет.' >&2; exit 1; }
        check_release "$previous"
        active=0; if systemctl is-active --quiet "$unit"; then active=1; fi
        if (( active )); then sudo systemctl stop "$unit"; fi
        link_version current "$previous"; link_version previous "$old"
        sudo systemctl daemon-reload
        if (( active )); then sudo systemctl start "$unit"; fi
        exit ;;
    --connect)
        [[ $# == 4 || $# == 5 ]] || { echo 'Нужны адрес VPS, пользователь, файл ключа хоста и при необходимости порт.' >&2; exit 1; }
        host=$2; login=$3; port=${5:-22}
        [[ $host =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ && $login =~ ^[a-z_][a-z0-9_-]*$ && $port =~ ^[1-9][0-9]{0,4}$ && $port -le 65535 ]]
        read -r type key _ < "$4"
        [[ $type == ssh-ed25519 && $key =~ ^[a-zA-Z0-9+/]+=*$ ]]
        printf '%s %s\n' "$type" "$key" | ssh-keygen -l -f -
        sudo test -f "$conf/id_ed25519"
        if sudo test -e "$conf/known_hosts"; then
            printf 'render %s %s\n' "$type" "$key" | sudo cmp -s - "$conf/known_hosts" || { echo 'Ключ VPS изменился. Сверьте его отпечаток.' >&2; exit 1; }
        else
            printf 'render %s %s\n' "$type" "$key" | sudo install -m644 /dev/stdin "$conf/known_hosts"
        fi
        sudo install -m644 /dev/stdin "$conf/.ssh_config.$$" <<EOF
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
        sudo mv -f "$conf/.ssh_config.$$" "$conf/ssh_config"
        sudo -u "$node" /usr/bin/python3 -I -B "$entry" --check
        sudo systemctl enable --now "$unit"
        exit ;;
    --check|--install|--update|--repair) [[ $# == 1 || $# == 2 ]] ;;
    "") [[ $# == 0 ]] ;;
    *) exit 2 ;;
esac
rev=${2:-$(git rev-parse HEAD)}
[[ "$rev" =~ ^[0-9a-f]{40}$ && $(git rev-parse --verify "$rev^{commit}") == "$rev" ]]
# Bootstrap scripts themselves must match the selected source.
for file in ops/stage-render-node.sh ops/install-render-node.sh; do
    [[ $(git hash-object "$file") == "$(git rev-parse "$rev:$file")" ]] || { echo 'Скрипт отличается от выбранного коммита.' >&2; exit 1; }
done
for tool in systemd-sysusers systemctl bwrap ssh ssh-keygen ffmpeg ffprobe ip nvidia-smi podman; do
    [[ -x /usr/bin/$tool ]] || { echo "Не установлен $tool" >&2; exit 1; }
done
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
stage=$work/package
bash ops/stage-render-node.sh "$stage" "$rev"
bwrap --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib /lib64 \
    --symlink usr/bin /bin --dev /dev --proc /proc --tmpfs /tmp \
    --dev-bind /dev/nvidia0 /dev/nvidia0 --dev-bind /dev/nvidiactl /dev/nvidiactl \
    --dev-bind /dev/nvidia-uvm /dev/nvidia-uvm \
    --ro-bind /sys/module /sys/module --ro-bind /etc/ssl/certs /etc/ssl/certs \
    --ro-bind /etc/ca-certificates /etc/ca-certificates --tmpfs /usr/local \
    --ro-bind "$stage/usr/local" /usr/local --chdir /tmp --clearenv \
    --setenv PATH /usr/bin /usr/bin/python3 -I -B "$entry" --check
[[ ${1:-} != --check ]] || exit 0

# Only manage our own unit (including the old, unversioned installer).
if [[ -e "$unitpath" && ! -L "$unitpath" ]]; then
    grep -Fxq 'ExecStart=/usr/bin/python3 -I -B /usr/local/libexec/threaddock-render-node.py --connect' "$unitpath" || { echo 'Файл службы не принадлежит этой установке.' >&2; exit 1; }
    sudo cp -n -- "$unitpath" "$unitpath.pre-versioned"
elif [[ -L "$unitpath" && $(readlink "$unitpath") != "$base/current/$unit" ]]; then exit 1; fi
if ! getent passwd "$node" >/dev/null; then
    printf '%s\n' 'u threaddock-render - "ThreadDock public media" /nonexistent /usr/bin/nologin' | sudo install -Dm644 /dev/stdin "$sysusers"
    sudo systemd-sysusers "$sysusers"
fi
IFS=: read -r _ _ uid _ _ home shell < <(getent passwd "$node")
[[ $uid != 0 && $home == /nonexistent && $shell == /usr/bin/nologin && $(id -Gn "$node") == "$node" ]]

sudo install -d -m755 "$base/releases"
active=0; if systemctl is-active --quiet "$unit"; then active=1; fi
if [[ ! -e "$base/releases/$rev" ]] || { [[ ${1:-} == --repair ]] && ! check_release "releases/$rev"; }; then
    hold=$(sudo mktemp -d "$base/releases/.incoming.XXXXXXXX")
    sudo cp -a --no-preserve=ownership "$stage$base/releases/$rev/." "$hold/"
    sudo chmod 755 "$hold"
    ( cd "$hold"; sha256sum --strict --status -c SHA256SUMS )
    if [[ -e "$base/releases/$rev" ]]; then
        if (( active )); then sudo systemctl stop "$unit"; fi
        sudo mv -T -- "$base/releases/$rev" "$hold.old"
    fi
    sudo mv -T -- "$hold" "$base/releases/$rev"
fi
check_release "releases/$rev"
old=$(readlink "$base/current" || :)
if (( active )); then sudo systemctl stop "$unit"; fi
switch_back() {
    if [[ -n "$old" ]]; then
        link_version current "$old"; sudo systemctl daemon-reload
        if (( active )); then sudo systemctl start "$unit"; fi
    elif [[ -f "$unitpath.pre-versioned" ]]; then
        sudo cp -T --remove-destination "$unitpath.pre-versioned" "$unitpath"; sudo systemctl daemon-reload
        if (( active )); then sudo systemctl start "$unit"; fi
    fi
}
trap switch_back ERR
link_version current "releases/$rev"
sudo ln -sfn "$base/current/$unit" "$unitpath"
sudo systemctl daemon-reload
sudo -u "$node" /usr/bin/python3 -I -B "$entry" --check
sudo install -d -m750 -g "$node" "$conf"
if ! sudo test -f "$conf/id_ed25519"; then
    sudo ssh-keygen -q -t ed25519 -N '' -C threaddock-render -f "$conf/id_ed25519"
fi
sudo chown "$node:$node" "$conf/id_ed25519"
sudo chmod 600 "$conf/id_ed25519"
if [[ -n "$old" && "$old" != "releases/$rev" ]]; then link_version previous "$old"; fi
if (( active )); then sudo systemctl start "$unit"; fi
trap - ERR
echo "Установлен $rev. Открытый ключ узла:"
sudo cat "$conf/id_ed25519.pub"
