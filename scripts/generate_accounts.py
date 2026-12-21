#!/usr/bin/env python3
"""Генерация учётных записей ClearML (fixed_users) из JSON-списка студентов.

Вход (JSON): список объектов {"name": "...", "username": "..."} — имя и
username известны заранее. Допустим также вариант {"accounts": [...]}.

Для каждой учётки:
  - генерируется случайный пароль из 16 символов [A-Za-z0-9];
  - username,name,plain password пишутся в выходной CSV (для раздачи студентам);
  - bcrypt-хэш (base64, формат pass_hashed: true) пишется в блок fixed_users
    конфига apiserver.

Режимы записи в конфиг:
  по умолчанию  — merge: существующие записи, не попавшие в roстер, сохраняются;
                  записи с совпадающим username перезаписываются;
  --replace     — блок users: [...] полностью заменяется сгенерированным.

Запуск (окружение conda с bcrypt):
    conda run -n clearml-tools python scripts/generate_accounts.py \
        --input students.json \
        [--config clearml/config/apiserver.conf] \
        [--output accounts.csv] [--replace] [--dry-run]

После изменения конфига перезапусти apiserver, чтобы пользователи были
созданы в БД (фиксированные пользователи синхронизируются при старте):
    docker compose restart apiserver
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import re
import secrets
import string
import sys
from pathlib import Path

try:
    import bcrypt
except ImportError:
    sys.exit(
        "Нужен модуль bcrypt. Запускай через conda-окружение:\n"
        "  conda run -n clearml-tools python scripts/generate_accounts.py ..."
    )

ALPHABET = string.ascii_letters + string.digits
PASSWORD_LEN = 16

# Символы, ломающие HOCON-строки/массивы в конфиге.
_FORBIDDEN = set('"[]{}\n\r\\')


def die(msg: str) -> None:
    print(f"ОШИБКА: {msg}", file=sys.stderr)
    sys.exit(1)


def gen_password() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(PASSWORD_LEN))


def hash_password(plain: str) -> str:
    h = base64.b64encode(bcrypt.hashpw(plain.encode(), bcrypt.gensalt())).decode()
    # самотест: хэш должен проверяться против исходного пароля
    if not bcrypt.checkpw(plain.encode(), base64.b64decode(h)):
        die("самотест bcrypt-хэша провален")
    return h


def load_accounts(path: str) -> list[dict[str, str]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        die(f"не удалось прочитать {path}: {e}")
    if isinstance(data, dict):
        data = data.get("accounts")
        if not isinstance(data, list):
            die("JSON-объект должен содержать список в ключе \"accounts\"")
    if not isinstance(data, list) or not data:
        die("ожидай непустой JSON-список учётных записей")

    accounts: list[dict[str, str]] = []
    seen: set[str] = set()
    for i, item in enumerate(data):
        if not isinstance(item, dict):
            die(f"элемент #{i}: ожидался объект {{\"name\": ..., \"username\": ...}}")
        name = str(item.get("name", "")).strip()
        username = str(item.get("username", "")).strip()
        if not name or not username:
            die(f"элемент #{i}: обязательны непустые \"name\" и \"username\"")
        if _FORBIDDEN & set(username) or _FORBIDDEN & set(name):
            die(f"элемент #{i}: forbidden-символы в name/username (кавычки, скобки, \\)")
        if username in seen:
            die(f"элемент #{i}: дубликат username {username!r}")
        seen.add(username)
        accounts.append({"name": name, "username": username})
    return accounts


def find_users_block(text: str) -> tuple[re.Match, int]:
    """Возвращает (match на 'users: [', индекс закрывающей ']')."""
    m = re.search(r"^([ \t]*)users:\s*\[", text, re.M)
    if not m:
        die("в конфиге не найден блок 'users: [' внутри fixed_users — "
            "добавь его вручную и повтори")
    depth = 1
    i = m.end()
    while i < len(text):
        c = text[i]
        if c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return m, i
        i += 1
    die("несбалансированные скобки в блоке 'users: ['")
    raise AssertionError  # недостижимо


ENTRY_RE = re.compile(
    r'\{\s*username:\s*"((?:[^"\\]|\\.)*)"\s*\n'
    r'\s*password:\s*"((?:[^"\\]|\\.)*)"\s*\n'
    r'\s*name:\s*"((?:[^"\\]|\\.)*)"\s*\n?\s*\}',
)


def parse_existing(text: str, m: re.Match, close_idx: int) -> list[dict[str, str]]:
    block = text[m.end():close_idx]
    return [
        {"username": u, "password": p, "name": n}
        for u, p, n in ENTRY_RE.findall(block)
    ]


def render_entry(indent: str, username: str, password: str, name: str) -> str:
    return (
        f"{indent}{{\n"
        f"{indent}    username: \"{username}\"\n"
        f"{indent}    password: \"{password}\"\n"
        f"{indent}    name: \"{name}\"\n"
        f"{indent}}}"
    )


def update_config(text: str, accounts: list[dict[str, str]],
                  hashes: dict[str, str], replace: bool) -> str:
    m, close_idx = find_users_block(text)
    users_indent = m.group(1)
    entry_indent = users_indent + "    "

    existing = parse_existing(text, m, close_idx)
    if not replace:
        new_usernames = {a["username"] for a in accounts}
        kept = [e for e in existing if e["username"] not in new_usernames]
    else:
        kept = []

    entries = [
        render_entry(entry_indent, e["username"], e["password"], e["name"])
        for e in kept
    ]
    entries += [
        render_entry(entry_indent, a["username"], hashes[a["username"]], a["name"])
        for a in accounts
    ]

    body = ("\n" + (",\n").join(entries) + "\n" + users_indent) if entries else ""
    new_text = text[:m.end()] + body + text[close_idx:]

    # pass_hashed/enabled должны быть истинной — иначе хэши не примутся
    fb = re.search(r"^([ \t]*)fixed_users\s*\{", new_text, re.M)
    if fb:
        indent = fb.group(1) + "    "
        block_end = new_text.find("}", fb.end())
        block_text = new_text[fb.end():block_end]
        additions = ""
        if "pass_hashed" not in block_text:
            additions += f"\n{indent}pass_hashed: true"
        if "enabled" not in block_text:
            additions += f"\n{indent}enabled: true"
        if additions:
            new_text = new_text[:fb.end()] + additions + new_text[fb.end():]
    return new_text


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--input", required=True, help="JSON-файл со списком {name, username}")
    ap.add_argument("--config", default="clearml/config/apiserver.conf",
                    help="путь к apiserver.conf (по умолчанию %(default)s)")
    ap.add_argument("--output", default="accounts.csv",
                    help="CSV с username,name,password (по умолчанию %(default)s)")
    ap.add_argument("--replace", action="store_true",
                    help="полностью заменить список users в конфиге (по умолчанию merge)")
    ap.add_argument("--dry-run", action="store_true",
                    help="ничего не записывать, только показать, что будет сделано")
    args = ap.parse_args()

    accounts = load_accounts(args.input)
    config_path = Path(args.config)
    if not config_path.exists():
        die(f"конфиг не найден: {config_path}")
    config_text = config_path.read_text(encoding="utf-8")

    pw_map: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for a in accounts:
        pw = gen_password()
        h = hash_password(pw)  # с самотестом checkpw внутри
        pw_map[a["username"]] = pw
        hashes[a["username"]] = h

    new_config = update_config(config_text, accounts, hashes, args.replace)

    print(f"Учётных записей: {len(accounts)}")
    for a in accounts:
        print(f"  {a['username']:<40} {a['name']}")
    print(f"Конфиг: {config_path} ({'replace' if args.replace else 'merge'})")
    print(f"CSV с паролями: {args.output} (plain-пароли, chmod 600, НЕ коммитить)")

    if args.dry_run:
        print("\n[DRY-RUN] файлы не изменены")
        return

    out_path = Path(args.output)
    with out_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["username", "name", "password"])
        for a in accounts:
            w.writerow([a["username"], a["name"], pw_map[a["username"]]])
    out_path.chmod(0o600)

    config_path.write_text(new_config, encoding="utf-8")

    print("\nГотово. Не забудь:")
    print(f"  1. docker compose restart apiserver   # создание пользователей в БД")
    print(f"  2. раздать {out_path} студентам и удалить файл после раздачи")


if __name__ == "__main__":
    main()