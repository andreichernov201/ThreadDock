"""Private operator console. Read only the collector's numeric snapshot on stdin."""

import argparse
import subprocess
import sys
import time

from ops.collect_metrics import CORE_SERIES, DETAIL_SERIES, NUMBER, QUEUES, RELEASE_SERIES, VERSION_SERIES, WORKERS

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
ALLOWED = CORE_SERIES | DETAIL_SERIES | {"threaddock_monitor_" + key for key in HOST}
STAGE_NAMES = {
    "worker_queue": "Очередь воркера",
    "classify": "Тип публикации",
    "instagram_apify": "Apify",
    "instagram_metadata": "Instagram",
    "tiktok_direct": "TikTok: файл",
    "tiktok_player": "TikTok: плеер",
    "gallery": "Галерея",
    "video_extractor": "Извлечение видео",
    "network_process": "Загрузка в процессе",
    "file_download": "Загрузка файла",
    "ffprobe": "Проверка формата",
    "remux": "Смена контейнера",
    "verify_packets": "Проверка потока",
    "decode": "Декодирование",
    "transcode": "Перекодирование",
    "video_prepare": "Подготовка видео",
}
ROUTE_REASONS = {
    "ok": "ПК",
    "busy": "занят",
    "disconnected": "разрыв",
    "invalid": "неверный результат",
    "budget": "ресурсы",
    "slower": "дольше VPS",
    "timeout": "тайм-аут",
    "fallback": "резерв",
    "no_node": "нет готового канала",
    "cancelled": "отменено",
}


def report(snapshot: str, now: int) -> str:
    values = {}
    release = None
    version = None
    for line in snapshot.splitlines():
        key, _, raw = line.partition(" ")
        if RELEASE_SERIES.fullmatch(key):
            if release is not None or raw != "1":
                raise ValueError("Invalid release detail")
            release = key.split('"')[1][:12]
        if VERSION_SERIES.fullmatch(key):
            if version is not None or raw != "1":
                raise ValueError("Invalid version detail")
            version = key.split('"')[1]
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
    label = " ".join(part for part in ("ThreadDock", version, release) if part)
    lines = [
        f"{label}   Снимок {int(now - timestamp)} с назад",
        f"Сбор {flag('monitor_probe_ok')}    Core {flag('ready')}    Воркеры {flag('monitor_workers_ready')}",
        f"Доступно RAM {number('monitor_host_memory_available_bytes', ' МиБ', 2**20)}    "
        f"Свободно на диске {number('disk_free_bytes', ' ГиБ', 2**30)}",
        f"Временный контекст {number('context_percent', '%')}    Проверка {flag('context_probe_ok')}",
        f"Apify    Лимит после резервов {number('apify_remaining_cents', ' USD', 100)}    "
        f"Зарезервировано публикаций {number('apify_reserved_posts')}",
        f"Core   RAM {number('memory_current_bytes', ' МиБ', 2**20)}   "
        f"Ожидание CPU {number('cpu_psi_percent', '%')}   OOM kill {number('oom_kill_total')}",
    ]
    if "public_spool_free_bytes" in values:
        lines.append(f"Буфер загрузчика: свободно {number('public_spool_free_bytes', ' ГиБ', 2**30)}")
    if "api_files_free_bytes" in values:
        lines.append(f"Диск Local Bot API: свободно {number('api_files_free_bytes', ' ГиБ', 2**30)}")
    if "apify_account_usage_microusd" in values:
        observed = values.get("apify_observed_timestamp_seconds", 0)
        if 0 < observed <= now:
            spent = number("apify_account_usage_microusd", " USD", 1_000_000)
            lines.append(f"Apify   Расход аккаунта {spent}   Сверено {(now - observed) / 3600:.1f} ч назад")
    if "archive_media_errors_total" in values:
        lines.append(f"Ошибки сохранения вложений {number('archive_media_errors_total')}")
    if "vault_pending_media" in values:
        lines.append(
            f"Вложения архива: ожидают {number('vault_pending_media')}   недоступны {number('vault_unavailable_media')}"
        )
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
    if "monitor_pc_idle" in values:
        lines.append(f"ПК   Готовых каналов {number('monitor_pc_idle')}   Задач {number('monitor_pc_active')}")
    for stage, label in (("node_fetch", "Загрузка с ПК"), ("remote_render", "Обработка на ПК")):
        decisions = []
        for reason, title in ROUTE_REASONS.items():
            key = f'monitor_pc_routes{{stage="{stage}",reason="{reason}"}}'
            if key in values:
                decisions.append(f"{title}: {number(key)}")
        if decisions:
            lines.append(label + " · " + ", ".join(decisions))
    for stage, label in STAGE_NAMES.items():
        p50, p95 = (
            number(f'monitor_stage_millis{{stage="{stage}",quantile="{q}"}}', " с", 1000) for q in ("0.5", "0.95")
        )
        if p50 != "—":
            ok = number(f'monitor_stage_samples{{stage="{stage}",outcome="ok"}}')
            error = number(f'monitor_stage_samples{{stage="{stage}",outcome="error"}}')
            lines.append(f"{label}    p50 {p50}   p95 {p95}   Успех {ok}   Ошибки {error}")
    lines.append(f"Снимок {age('backup_snapshot')}    Проверка восстановления {age('restore_verified')}")
    if "monitor_vault_integrity_verified_timestamp_seconds" in values:
        lines.append(f"Целостность архива проверена {age('vault_integrity_verified')}")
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
