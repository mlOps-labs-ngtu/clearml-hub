#!/usr/bin/env python3
"""Рендер haproxy/haproxy.cfg.j2 -> haproxy/haproxy.cfg из .env.

Читает .env в корне репозитория (простой парсинг KEY=VALUE; комментарии и
пустые строки игнорируются):
  HAPROXY_STATS_USER (default "admin"), HAPROXY_STATS_PASS.
Хэш пароля: openssl passwd -6 (читается из stdin, не светится в ps).
Если HAPROXY_STATS_PASS пуст — хэш равна литералу "!disabled!"
(юзер существует, логин всегда 401).

Запуск:
    conda run -n clearml-tools python scripts/render_haproxy_cfg.py
Зависимость (единоразово):
    conda run -n clearml-tools pip install jinja2
"""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENV_FILE = REPO / ".env"
TEMPLATE = REPO / "haproxy" / "haproxy.cfg.j2"
OUTPUT = REPO / "haproxy" / "haproxy.cfg"


def read_env(path: Path) -> dict:
    env = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def main() -> int:
    try:
        from jinja2 import Environment, FileSystemLoader
    except ImportError:
        print(
            "jinja2 не установлен: conda run -n clearml-tools pip install jinja2",
            file=sys.stderr,
        )
        return 1

    if not TEMPLATE.exists():
        print(f"шаблон не найден: {TEMPLATE}", file=sys.stderr)
        return 1

    env = read_env(ENV_FILE)
    stats_user = env.get("HAPROXY_STATS_USER") or "admin"
    password = env.get("HAPROXY_STATS_PASS") or ""

    if password:
        stats_hash = subprocess.run(
            ["openssl", "passwd", "-6", "-stdin"],
            input=password,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    else:
        stats_hash = "!disabled!"

    jinja = Environment(loader=FileSystemLoader(TEMPLATE.parent), keep_trailing_newline=True)
    rendered = jinja.get_template(TEMPLATE.name).render(
        stats_user=stats_user, stats_hash=stats_hash
    )
    # haproxy требует LF на последней строке (иначе ALERT "Missing LF on last line")
    if not rendered.endswith("\n"):
        rendered += "\n"
    OUTPUT.write_text(rendered, encoding="utf-8")
    print(
        f"OK: {OUTPUT.relative_to(REPO)} отрендерен "
        f"(stats_user={stats_user}, password={'set' if password else 'empty -> !disabled!'})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())