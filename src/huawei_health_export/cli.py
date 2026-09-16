import argparse
import json
import sys
from pathlib import Path

import httpx
from filelock import FileLock, Timeout

from .api import HealthAPI
from .auth import Auth
from .config import Config
from .exporter import export, plan


def main():
    parser = argparse.ArgumentParser(description="Huawei Health: read-only выгрузка JSON")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("auth-start", help="Создать URL однократной авторизации")
    sub.add_parser("auth-finish", help="Прочитать callback URL из stdin и сохранить токены")
    run = sub.add_parser(
        "export", help="Выгрузка: по умолчанию 7 полных суток + сегодня или дозагрузка"
    )
    run.add_argument(
        "--from", "--since", dest="since", help="Начальная дата YYYY-MM-DD включительно"
    )
    run.add_argument("--to", dest="until", help="Конечная дата YYYY-MM-DD включительно")
    run.add_argument(
        "--dry-run",
        action="store_true",
        help="Показать период без сети, токенов и записи",
    )
    sub.add_parser("catalog", help="Показать включённые типы данных")
    args = parser.parse_args()
    try:
        config = Config.load(args.config)
        if args.command == "catalog":
            print(
                json.dumps(
                    {
                        "streams": config.streams,
                        "workouts": config.workouts,
                        "detail_types": config.workout_details,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.command == "export" and args.dry_run:
            period, _ = plan(config, args.since, args.until)
            print(
                json.dumps(
                    {
                        **period.metadata(),
                        "timezone": config.timezone,
                        "days": [d.start.date().isoformat() for d in period.days()],
                        "updates_checkpoint": args.since is None,
                    },
                    indent=2,
                )
            )
            return 0
        config.require_credentials()
        config.state.mkdir(parents=True, exist_ok=True)
        with (
            FileLock(config.state / "sync.lock", timeout=0),
            httpx.Client(timeout=60, follow_redirects=False) as http,
        ):
            auth = Auth(config, http)
            if args.command == "auth-start":
                print(auth.start())
            elif args.command == "auth-finish":
                callback = input("Полный URL после авторизации (с code и state): ")
                auth.finish(callback)
                print("Авторизация сохранена. Можно запускать export.")
            else:
                auth.token()
                print(export(config, HealthAPI(config, http, auth), args.since, args.until))
        return 0
    except Timeout:
        print("Уже выполняется другая операция; повторите позже.", file=sys.stderr)
        return 3
    except (
        ValueError,
        OSError,
        RuntimeError,
        httpx.HTTPError,
        KeyError,
        EOFError,
    ) as error:
        # HTTP exception strings can include authorization URLs; never print them.
        message = (
            "Ошибка сети или файлов; проверьте доступность и конфигурацию."
            if isinstance(error, (httpx.HTTPError, OSError))
            else str(error)
        )
        print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
