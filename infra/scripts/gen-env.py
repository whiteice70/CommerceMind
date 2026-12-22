#!/usr/bin/env python3
"""Generate local .env / .env.test for CommerceMind infrastructure.

- Never prints secret values.
- Preserves every non-empty existing value (passwords, ports, config).
- Fills only missing keys or empty secret fields.
- Generates independent random secrets for each service/credential.
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import sys
from pathlib import Path

INFRA_DIR = Path(__file__).resolve().parent.parent
TEMPLATE = INFRA_DIR / ".env.example"

# 64 hex chars (32 random bytes) each, generated independently.
SECRET_KEYS = [
    "PG_ADMIN_PASSWORD",
    "PG_MIGRATOR_PASSWORD",
    "PG_APP_PASSWORD",
    "CHECKPOINT_MIGRATOR_PASSWORD",
    "CHECKPOINT_APP_PASSWORD",
    "SPAN_WRITER_DB_PASSWORD",
    "OUTBOX_DB_PASSWORD",
    "JOB_RUNNER_DB_PASSWORD",
    "CACHE_PASSWORD",
    "BROKER_PASSWORD",
    "MINIO_ROOT_PASSWORD",
    "NEO4J_PASSWORD",
    "ES_PASSWORD",
    "JWT_SIGNING_KEY",
    "DOCS_S3_SECRET_KEY",
    "MILVUS_S3_SECRET_KEY",
    "LF_S3_SECRET_KEY",
    "ES_APP_PASSWORD",
    "GRAFANA_ADMIN_PASSWORD",
    "LF_PG_PASSWORD",
    "LF_REDIS_PASSWORD",
    "LF_CLICKHOUSE_PASSWORD",
    "LF_NEXTAUTH_SECRET",
    "LF_SALT",
    "LF_ENCRYPTION_KEY",
]

# Optional / issued-later fields stay empty unless the user fills them.
ALLOW_EMPTY = {
    "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY",
    "LLM_API_KEY",
    "LLM_FALLBACK_API_KEY",
    "LF_INIT_ORG_ID",
    "LF_INIT_ORG_NAME",
    "LF_INIT_PROJECT_ID",
    "LF_INIT_PROJECT_NAME",
    "LF_INIT_EMAIL",
    "LF_INIT_PASSWORD",
}

TEST_OVERRIDES = {
    "COMPOSE_PROJECT_NAME": "cmh_local",
    "APP_ENV": "test",
    "LANGFUSE_PORT": "13000",
    "GRAFANA_PORT": "13001",
    "PROMETHEUS_PORT": "19090",
    "MINIO_API_PORT": "19100",
    "MINIO_CONSOLE_PORT": "19001",
    "NEO4J_BROWSER_PORT": "17474",
    "NEXTAUTH_URL": "http://127.0.0.1:13000",
    "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT": "http://127.0.0.1:19100",
}

LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        m = LINE_RE.match(line)
        if m:
            values[m.group(1)] = m.group(2).strip()
    return values


def read_template() -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for raw in TEMPLATE.read_text(encoding="utf-8").splitlines():
        m = LINE_RE.match(raw.strip())
        if m:
            items.append((m.group(1), m.group(2).strip()))
    return items


def is_hex(value: str, length: int = 64) -> bool:
    return bool(re.fullmatch(rf"[0-9a-f]{{{length}}}", value))


def generate(target: Path, template_items: list[tuple[str, str]], is_test: bool, check_only: bool) -> int:
    existing = parse_env_file(target)
    template_keys = [k for k, _ in template_items]

    values: dict[str, str] = {}
    for key, default in template_items:
        if key in existing:
            values[key] = existing[key]
        else:
            values[key] = default

    # Fresh test file uses isolated non-secret overrides; existing values are preserved.
    if is_test:
        for key, val in TEST_OVERRIDES.items():
            if not existing or not values.get(key):
                values[key] = val

    if not existing:
        if is_test:
            values["COMPOSE_PROJECT_NAME"] = TEST_OVERRIDES["COMPOSE_PROJECT_NAME"]
            values["APP_ENV"] = TEST_OVERRIDES["APP_ENV"]
        else:
            values["COMPOSE_PROJECT_NAME"] = "cm_dev"
            values["APP_ENV"] = "development"

    generated: list[str] = []
    for key in SECRET_KEYS:
        if key not in values:
            continue
        if not values[key]:
            if check_only:
                print(f"ERROR: {target.name}: {key} is empty", file=sys.stderr)
                return 1
            values[key] = secrets.token_hex(32)
            generated.append(key)

    errors: list[str] = []
    for key in SECRET_KEYS:
        v = values.get(key, "")
        if not v:
            errors.append(f"{key} is empty")
        elif key == "LF_SALT":
            if len(v) < 16:
                errors.append("LF_SALT is too short")
        elif not is_hex(v):
            errors.append(f"{key} must be 64 lowercase hex characters")
    for key in template_keys:
        if key not in SECRET_KEYS and key not in ALLOW_EMPTY and not values.get(key):
            errors.append(f"{key} is empty")
    if values.get("LF_INIT_EMAIL") and not all(
        values.get(k) for k in ("LF_INIT_PASSWORD", "LF_INIT_ORG_ID", "LF_INIT_ORG_NAME", "LF_INIT_PROJECT_ID", "LF_INIT_PROJECT_NAME")
    ):
        errors.append("LF_INIT_EMAIL requires LF_INIT_PASSWORD and org/project init fields")
    if errors:
        for e in errors:
            print(f"ERROR: {target.name}: {e}", file=sys.stderr)
        return 1

    if check_only:
        print(f"OK: {target.name} validated ({len(template_keys)} keys, {len(SECRET_KEYS)} non-empty secrets)")
        return 0

    if target.exists():
        lines = target.read_text(encoding="utf-8").splitlines()
        out_lines: list[str] = []
        seen: set[str] = set()
        for raw in lines:
            m = LINE_RE.match(raw.strip())
            if m and m.group(1) in values and not raw.strip().startswith("#"):
                key = m.group(1)
                seen.add(key)
                out_lines.append(f"{key}={values[key]}")
            else:
                out_lines.append(raw)
        missing = [k for k in template_keys if k not in seen]
        if missing:
            if out_lines and out_lines[-1].strip():
                out_lines.append("")
            out_lines.append("# Added by gen-env.py (missing keys filled; existing values preserved)")
            for k in missing:
                out_lines.append(f"{k}={values[k]}")
        content = "\n".join(out_lines) + "\n"
    else:
        out_lines = []
        for raw in TEMPLATE.read_text(encoding="utf-8").splitlines():
            m = LINE_RE.match(raw.strip())
            if m and m.group(1) in values:
                out_lines.append(f"{m.group(1)}={values[m.group(1)]}")
            else:
                out_lines.append(raw)
        content = "\n".join(out_lines) + "\n"

    # Do not rewrite an unchanged file (keeps NTFS ACL and mtimes intact).
    if target.exists() and target.read_text(encoding="utf-8") == content:
        print(f"UNCHANGED: {target.name} (no existing value modified)")
        return 0

    tmp = target.with_suffix(target.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    print(f"WROTE: {target.name} (keys={len(template_keys)}, generated_secrets={len(generated)}, preserved_existing={bool(existing)})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="validate only, do not write")
    parser.add_argument("--env-file", type=Path, help="validate/fill one specific env file")
    parser.add_argument("--test-only", action="store_true", help="only generate/check .env.test")
    args = parser.parse_args()

    if not TEMPLATE.exists():
        print(f"ERROR: template not found: {TEMPLATE}", file=sys.stderr)
        return 1
    items = read_template()

    if args.env_file:
        target = args.env_file if args.env_file.is_absolute() else (INFRA_DIR / args.env_file)
        is_test = target.name == ".env.test"
        return generate(target, items, is_test, args.check)

    rc = 0
    if not args.test_only:
        rc |= generate(INFRA_DIR / ".env", items, False, args.check)
    rc |= generate(INFRA_DIR / ".env.test", items, True, args.check)
    if not args.check:
        print("NOTE: back up .env and .env.test to encrypted storage controlled by you. Never print or commit them.")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
