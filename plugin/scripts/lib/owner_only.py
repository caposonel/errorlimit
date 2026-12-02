from __future__ import annotations

import re

OWNER_ONLY_RULES = [
    (re.compile(r"(^|[\s;&|])(docker|docker-compose|podman|nerdctl)\b"), "a container command"),
    (re.compile(r"(^|[\s;&|])(psql|mysql|mysqladmin|mongosh|mongo|sqlite3|redis-cli|pgcli|mycli|clickhouse-client|"
                r"cqlsh|sqlcmd|flyway|liquibase|dbmate)\b|\bprisma\s+(migrate|db)\b|\balembic\s+(upgrade|downgrade)\b|"
                r"\bmanage\.py\s+migrate\b|\brails\s+db:"), "a database command"),
    (re.compile(r"(^|[\s;&|])(vercel|netlify|fly|flyctl|heroku|firebase|serverless|sls|wrangler|railway|cdk|pulumi|"
                r"gcloud|aws|az|kubectl|helm|terraform|ansible-playbook)\b[^|;&]*\b(deploy|apply|destroy|publish|"
                r"release|rollout|promote|upgrade)\b|(^|[\s;&|])(npm|pnpm|yarn|bun|make|just|rake|fab|inv|invoke)"
                r"\s+(run\s+)?deploy\b|(^|[;&|])\s*\.?/?deploy\S*"), "a deployment"),
]
def owner_only_reason(command: str) -> str | None:
    for rx, what in OWNER_ONLY_RULES:
        if rx.search(command):
            return (f"this is {what}: Claude does not run deploy, container or database commands (rule: owner-only "
                    "commands); the owner runs them from their own terminal.")
    return None
