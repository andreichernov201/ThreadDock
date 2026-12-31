"""Private operator console. Read only the collector's numeric snapshot on stdin."""

import argparse
import subprocess
import sys
import time

from ops.collect_metrics import CORE_SERIES, NUMBER, QUEUES, WORKERS

HOST = {
    "collected_timestamp_seconds",
    "probe_ok",
    "workers_ready",
    "host_memory_available_bytes",
    "host_memory_total_bytes",
    "backup_snapshot_timestamp_seconds",
    "restore_verified_timestamp_seconds",
}
HOST.update(f"{worker}_{field}" for worker in WORKERS for field in ("ready", "memory_bytes", "cpu_psi_percent"))
ALLOWED = CORE_SERIES | {"threaddock_monitor_" + key for key in HOST}


def report(snapshot: str, now: int) -> str:
    values = {}
    for line in snapshot.splitlines():
        key, _, raw = line.partition(" ")
        if key not in ALLOWED:
            continue
        if key.removeprefix("threaddock_") in values or not NUMBER.fullmatch(raw):
            raise ValueError("Invalid snapshot")
        values[key.removeprefix("threaddock_")] = float(raw)

    def number(key, suffix="", divisor=1):
        if key not in values:
            return "—"
        return f"{values[key] / divisor:,.2f}".rstrip("0").rstrip(".") + suffix

    def flag(key):
        return {0: "сбой", 1: "OK"}.get(values.get(key), "—")

    def age(key):
        stamp = values.get("monitor_" + key + "_timestamp_seconds", 0)
        if not 0 < stamp <= now:
            return "нет квитанции"
        return f"{(now - stamp) / 3600:.1f} ч назад"

    timestamp = values.get("monitor_collected_timestamp_seconds", 0)
    if not 0 < timestamp <= now or now - timestamp > 180:
        return "ThreadDock    Нет свежего снимка. Состояние неизвестно."
    lines = [
        f"ThreadDock    Снимок {int(now - timestamp)} с назад",
        f"Сбор {flag('monitor_probe_ok')}    Core {flag('ready')}    Воркеры {flag('monitor_workers_ready')}",
        f"Доступно RAM {number('monitor_host_memory_available_bytes', ' МиБ', 2**20)}    "
        f"Свободно на диске {number('disk_free_bytes', ' ГиБ', 2**30)}",
        f"Временный контекст {number('context_percent', '%')}    Проверка {flag('context_probe_ok')}",
        f"Apify    Лимит после резервов {number('apify_remaining_cents', ' USD', 100)}    "
        f"Зарезервировано публикаций {number('apify_reserved_posts')}",
        f"Core   RAM {number('memory_current_bytes', ' МиБ', 2**20)}   "
        f"Ожидание CPU {number('cpu_psi_percent', '%')}   OOM kill {number('oom_kill_total')}",
    ]
    for worker in WORKERS:
        key = f"monitor_{worker}_"
        if key + "ready" in values:
            lines.append(
                f"{worker:<8} {flag(key + 'ready')}   RAM {number(key + 'memory_bytes', ' МиБ', 2**20)}   "
                f"Ожидание CPU {number(key + 'cpu_psi_percent', '%')}"
            )
    lines += [
        "",
        "Очереди         Ожидают   В работе   Отправка   Ошибки   Неясный исход",
    ]
    for queue, states in QUEUES.items():

        def count(state, queue=queue):
            return number(f'jobs{{queue="{queue}",state="{state}"}}')

        lines.append(
            f"{queue:<15} {count(states[0]):>7} {count(states[1]):>10} {count('sending'):>10} "
            f"{count('failed'):>8} {count('uncertain'):>15}"
        )
    lines.append(f"Самое долгое ожидание {number('oldest_queued_seconds', ' с')}")
    for phase, label in (("prepare", "Подготовка"), ("deliver", "Доставка")):
        row = [number(f'phase_seconds{{phase="{phase}",quantile="{q}"}}', " с") for q in ("0.5", "0.95", "0.99")]
        lines.append(f"{label:<14} p50 / p95 / p99    " + " / ".join(row))
    lines.append(
        f"Подготовлено {number('prepared_total')}    Из кэша Telegram {number('telegram_hits_total')}    "
        f"Повторы {number('retried_total')}"
    )
    lines.append(f"Снимок {age('backup_snapshot')}    Проверка восстановления {age('restore_verified')}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = {"pause": "stop", "resume": "start", "status": "is-active"}
    parser.add_argument("--local-node", choices=tuple(actions))
    args = parser.parse_args()
    if args.local_node:
        command = ["/usr/bin/systemctl", actions[args.local_node], "threaddock-render-node.service"]
        raise SystemExit(subprocess.run(command, check=False).returncode)
    try:
        data = sys.stdin.buffer.read(16385)
        if len(data) > 16384:
            raise ValueError
        print(report(data.decode("ascii"), int(time.time())))
    except ValueError:
        raise SystemExit("Некорректный снимок мониторинга") from None


if __name__ == "__main__":
    main()
