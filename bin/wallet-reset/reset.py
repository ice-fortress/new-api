#!/usr/bin/env python3
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from urllib.parse import unquote, urlsplit
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

APP = "new-api"
DB = "new-api-postgres"
REDIS = "new-api-redis"
GATE_IMAGE = "new-api-wallet-gate:2"
STATUS_URL = os.environ.get("NEW_API_WALLET_STATUS_URL")
STATE = Path.home() / ".local/state/new-api/wallet-reset"
JOURNAL = STATE / "maintenance.json"
ZONE = ZoneInfo("Asia/Shanghai")
TARGET = 25_000_000
IDLE_SECONDS = 45
GATE = "new_api_wallet_reset"

AUDIT = r"""
SELECT format('SELECT jsonb_build_object(''balances'', balances_before, ''affected'', affected)
               FROM new_api_ops.wallet_resets WHERE reset_month = %L', :'month')
WHERE to_regclass('new_api_ops.wallet_resets') IS NOT NULL
\gexec
"""

APPLY = """
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '20s';
CREATE SCHEMA IF NOT EXISTS new_api_ops;
CREATE TABLE IF NOT EXISTS new_api_ops.wallet_resets (
    reset_month date PRIMARY KEY,
    target_quota bigint NOT NULL,
    balances_before jsonb NOT NULL,
    affected integer NOT NULL,
    reset_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
WITH balances AS MATERIALIZED (
    SELECT id, quota FROM public.users WHERE deleted_at IS NULL ORDER BY id FOR UPDATE
), run AS (
    INSERT INTO new_api_ops.wallet_resets (reset_month, target_quota, balances_before, affected)
    SELECT :'month'::date, :target, jsonb_object_agg(id::text, quota),
           count(*) FILTER (WHERE quota IS DISTINCT FROM :target)
    FROM balances HAVING count(*) > 0
    ON CONFLICT (reset_month) DO NOTHING
    RETURNING target_quota
)
UPDATE public.users AS u SET quota = run.target_quota
FROM balances, run WHERE u.id = balances.id AND u.quota IS DISTINCT FROM run.target_quota;
COMMIT;
"""

UNDO = """
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '20s';
WITH reset AS (
    DELETE FROM new_api_ops.wallet_resets WHERE reset_month = :'month'::date
    RETURNING target_quota, balances_before
)
UPDATE public.users AS u SET quota = (prior.value #>> '{}')::bigint
FROM reset, jsonb_each(reset.balances_before) AS prior
WHERE u.id = prior.key::bigint AND u.deleted_at IS NULL AND u.quota = reset.target_quota;
COMMIT;
"""

TASKS = """
SELECT (SELECT count(*) FROM public.tasks
        WHERE progress != '100%' AND status NOT IN ('SUCCESS','FAILURE'))
     + (SELECT count(*) FROM public.midjourneys WHERE progress != '100%');
"""

DB_CLIENTS = """
SELECT count(*) FROM pg_stat_activity
WHERE backend_type = 'client backend' AND datname = current_database() AND pid <> pg_backend_pid();
"""


def execute(args, data=None, timeout=15, allow_error=False):
    result = subprocess.run(args, input=data, text=True, capture_output=True, timeout=timeout)
    if result.returncode and not allow_error:
        raise RuntimeError(f"{' '.join(args[:4])}: {result.stderr.strip() or result.stdout.strip()}")
    return result


def docker(*args, **kwargs):
    return execute(["docker", *args], **kwargs).stdout.strip()


def pg(sql, month=""):
    return docker(
        "exec", "-i", DB, "sh", "-c",
        'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"',
        "psql", "-v", f"month={month}", "-v", f"target={TARGET}", data=sql, timeout=30,
    )


def redis(*args):
    return docker(
        "exec", REDIS, "sh", "-c",
        'REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli -e -n 0 --raw "$@"', "redis-cli", *args,
    )


def audit(month):
    result = pg(AUDIT, month)
    return json.loads(result) if result else None


def info():
    return json.loads(docker("inspect", APP))[0]


def healthy(wait=5):
    if not STATUS_URL:
        raise RuntimeError("Set NEW_API_WALLET_STATUS_URL to the instance status endpoint")
    deadline = time.monotonic() + wait
    while True:
        try:
            with urllib.request.urlopen(STATUS_URL, timeout=3) as response:
                status = json.load(response)
            if status["success"] and status["data"]["quota_per_unit"] == TARGET // 50:
                return status["data"].get("version", "unknown")
        except (OSError, ValueError, KeyError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError("New API status endpoint or quota conversion check failed")
        time.sleep(1)


def nft(*args, data=None):
    return execute(
        ["docker", "run", "--rm", "--pull=never", "-i", "--network", f"container:{APP}",
         "--cap-drop", "ALL", "--cap-add", "NET_ADMIN", GATE_IMAGE, *args],
        data=data, timeout=20, allow_error=True,
    )


def close_ingress():
    rules = f"""
add table inet {GATE}
add chain inet {GATE} input {{ type filter hook input priority -5; policy accept; }}
add rule inet {GATE} input tcp dport 3000 tcp flags & (syn | ack) == syn reject with tcp reset
"""
    # Proxies can send a new HTTP/1 request on an established connection. Drop
    # its request start during maintenance without resetting an in-flight stream.
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "CONNECT"):
        prefix = f"{method} /".encode("ascii")
        # The TCP data offset is measured in 32-bit words and includes options.
        for header_words in range(5, 16):
            rules += (f"add rule inet {GATE} input tcp dport 3000 "
                      f"tcp doff {header_words} @th,{32 * header_words},{8 * len(prefix)} "
                      f"0x{prefix.hex()} counter drop\n")
    result = nft("-f", "-", data=rules)
    if result.returncode:
        raise RuntimeError(f"Could not gate New API ingress: {result.stderr.strip()}")


def open_ingress():
    result = nft("delete", "table", "inet", GATE)
    if result.returncode and "No such file or directory" not in result.stderr:
        raise RuntimeError(f"Could not release New API ingress: {result.stderr.strip()}")


def save(state, phase):
    state["phase"] = phase
    draft = JOURNAL.with_suffix(".tmp")
    draft.write_text(json.dumps(state))
    draft.replace(JOURNAL)


def sockets_idle(expected):
    # A keep-alive socket can stay established long after its last HTTP request.
    result = execute(
        ["docker", "run", "--rm", "--pull=never", "--network", f"container:{APP}",
         "--cap-drop", "ALL", "--cap-add", "NET_ADMIN", "--entrypoint", "/sbin/ss",
         GATE_IMAGE, "-tniH", "state", "established", "sport = :3000"],
    )
    rows = [line for line in result.stdout.splitlines() if line.strip()]
    if len(rows) != 2 * expected:
        return False
    for head, detail in zip(rows[::2], rows[1::2]):
        queues = head.split()
        if queues[0] == "ESTAB":
            queues = queues[1:]
        ages = re.findall(r"last(?:snd|rcv):(\d+)", detail)
        if queues[:2] != ["0", "0"] or len(ages) != 2 or min(map(int, ages)) < IDLE_SECONDS * 1000:
            return False
    return True


def settled_since(started):
    log = execute(["docker", "logs", "--since", str(started), "--timestamps", APP])
    lines = (log.stdout + "\n" + log.stderr).splitlines()
    if any("failed to batch update" in line for line in lines):
        raise RuntimeError("A batch write reported an error during the drain")
    batches = sorted(line for line in lines if "batch update started" in line or "batch update finished" in line)
    if batches and "batch update finished" not in batches[-1]:
        return False
    last_consume = int(pg(
        "SELECT coalesce(max(created_at), 0) FROM public.logs "
        f"WHERE type = 2 AND quota <> 0 AND created_at >= {started};"))
    if last_consume:
        if not batches:
            return False
        flushed_at = datetime.fromisoformat(batches[-1].split()[0].replace("Z", "+00:00")).timestamp()
        if last_consume > flushed_at:
            return False
    return True


def verify_wallet_cache():
    balances = json.loads(pg(
        "SELECT coalesce(jsonb_object_agg(id::text, quota), '{}'::jsonb) "
        "FROM public.users WHERE deleted_at IS NULL;"))
    keys = [f"user:{user_id}" for user_id in balances]
    lookup = """
local found = {}
for _, key in ipairs(KEYS) do
    local quota = redis.call('HGET', key, 'Quota')
    if quota then
        table.insert(found, key)
        table.insert(found, quota)
    end
end
return found
"""
    for offset in range(0, len(keys), 200):
        chunk = keys[offset:offset + 200]
        found = redis("EVAL", lookup, str(len(chunk)), *chunk).splitlines()
        for key, quota in zip(found[::2], found[1::2], strict=True):
            if int(quota) != balances[key.removeprefix("user:")]:
                raise RuntimeError("An unflushed wallet change is still present in Redis")


def drain(interval, started):
    # Wait for in-flight HTTP work and two complete batch intervals.
    deadline = time.monotonic() + 150
    idle_check_at = time.monotonic() + min(IDLE_SECONDS, 2 * interval + 2)
    quiet_since = None
    while time.monotonic() < deadline:
        connections = int(docker("exec", APP, "awk",
            '$2 ~ /:0BB8$/ && $4 ~ /^(01|03|08)$/ {n++} END {print n+0}',
            "/proc/net/tcp", "/proc/net/tcp6"))
        now = time.monotonic()
        idle = not connections or (now >= idle_check_at and sockets_idle(connections))
        if not idle or int(pg(TASKS)):
            quiet_since = None
        elif quiet_since is None:
            quiet_since = now
        if quiet_since is not None and now - quiet_since >= 2 * interval + 2 and settled_since(started):
            verify_wallet_cache()
            print(f"Ingress drained, settlement verified, idle keep-alive sockets={connections}.", flush=True)
            return
        time.sleep(2)
    raise RuntimeError("Timed out waiting for connections, async tasks or batch writes to drain")


def recover():
    if not JOURNAL.exists():
        return
    state = json.loads(JOURNAL.read_text())
    current = info()
    if current["Id"] != state["container"]:
        raise RuntimeError("New API container identity changed during maintenance")
    failed = None
    if current["State"]["Running"]:
        open_ingress()
    else:
        if state["phase"] == "drain":
            raise RuntimeError("New API stopped before the job requested a stop")
        if state["phase"] == "stop":
            month = state["month"]
            run = audit(month)
            if run:
                try:
                    totals = pg(f"SELECT count(*), count(*) FILTER (WHERE quota IS DISTINCT FROM {TARGET}) "
                                "FROM public.users WHERE deleted_at IS NULL;")
                    if totals != f"{len(run['balances'])}|0":
                        raise RuntimeError(f"Reset verification found unexpected wallet totals: {totals}")
                    keys = [f"user:{int(user_id)}" for user_id in run["balances"]]
                    removed = 0
                    for offset in range(0, len(keys), 200):
                        chunk = keys[offset:offset + 200]
                        removed += int(redis("DEL", *chunk))
                        if redis("EXISTS", *chunk) != "0":
                            raise RuntimeError("Wallet cache entries remained after invalidation")
                    print(f"{month[:7]}: wallets={len(keys)} changed={run['affected']} "
                          f"target={TARGET} redis_entries_removed={removed}", flush=True)
                except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
                    pg(UNDO, month)
                    failed = RuntimeError(f"Reset reverted before reopening traffic: {error}")
            save(state, "start")
        docker("start", APP, timeout=50)
    print(f"New API available: {healthy(45)}", flush=True)
    JOURNAL.unlink()
    if failed:
        raise failed


def run():
    recover()
    today = datetime.now(ZONE).date()
    if today.day != 1:
        raise RuntimeError("This job runs only on day 1 in Asia/Shanghai")
    month = today.isoformat()
    run = audit(month)
    if run:
        print(f"{month[:7]} already reset: wallets={len(run['balances'])}, changed={run['affected']}", flush=True)
        return

    current = info()
    if not current["State"]["Running"]:
        raise RuntimeError("New API must be active before starting maintenance")
    live_env = dict(line.split("=", 1) for line in current["Config"]["Env"] if "=" in line)
    interval = int(live_env.get("BATCH_UPDATE_INTERVAL", "5"))
    if not 1 <= interval <= 30:
        raise RuntimeError("Unsupported batch flush interval on New API")
    sql_url = urlsplit(live_env["SQL_DSN"])
    sql_env = dict(line.split("=", 1) for line in
                   json.loads(docker("inspect", DB))[0]["Config"]["Env"] if "=" in line)
    if (sql_url.scheme not in ("postgres", "postgresql") or sql_url.hostname not in ("postgres", DB)
            or sql_url.port not in (None, 5432) or unquote(sql_url.path.lstrip("/")) != sql_env.get("POSTGRES_DB")
            or unquote(sql_url.username or "") != sql_env.get("POSTGRES_USER")):
        raise RuntimeError("New API PostgreSQL settings no longer match the maintenance target")
    redis_url = urlsplit(live_env["REDIS_CONN_STRING"])
    redis_env = dict(line.split("=", 1) for line in
                     json.loads(docker("inspect", REDIS))[0]["Config"]["Env"] if "=" in line)
    if (redis_url.scheme != "redis" or redis_url.hostname not in ("redis", REDIS)
            or redis_url.port not in (None, 6379) or redis_url.path not in ("", "/", "/0")
            or redis_url.username not in (None, "", "default")
            or unquote(redis_url.password or "") != redis_env.get("REDIS_PASSWORD")):
        raise RuntimeError("New API Redis settings no longer match the maintenance target")
    healthy()
    if redis("PING") != "PONG":
        raise RuntimeError("Wallet Redis preflight failed")
    if int(pg(TASKS)):
        raise RuntimeError("Pending asynchronous tasks prevent starting the wallet reset")

    state = {"container": current["Id"], "month": month}
    save(state, "drain")
    try:
        started = int(time.time()) - 2 * interval
        close_ingress()
        print("New connections paused. Waiting for in-flight work.", flush=True)
        drain(interval, started)
        save(state, "stop")
        stopping_at = int(time.time())
        docker("stop", "--time", "130", APP, timeout=145)
        shutdown_log = execute(["docker", "logs", "--since", str(stopping_at), APP])
        shutdown_messages = shutdown_log.stdout + shutdown_log.stderr
        stopped = info()["State"]
        if (stopped["Running"] or stopped["ExitCode"] != 0 or stopped["OOMKilled"]
                or "server forced to shutdown" in shutdown_messages):
            raise RuntimeError("New API did not shut down gracefully")
        if int(pg(DB_CLIENTS)) or int(pg(TASKS)):
            raise RuntimeError("Other database clients or unfinished tasks remain after shutdown")
        if not settled_since(started):
            raise RuntimeError("The last wallet settlement was not followed by a completed batch")
        verify_wallet_cache()
        if datetime.now(ZONE).date() != today:
            raise RuntimeError("Wallet period changed during the maintenance window")
        pg(APPLY, month)
        if not audit(month):
            raise RuntimeError("No non-deleted wallets were found")
    finally:
        recover()


if __name__ == "__main__":
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if sys.argv[1:] == ["recover"]:
                recover()
            else:
                run()
        except Exception as error:
            print(f"Wallet reset failed: {error}", file=sys.stderr, flush=True)
            sys.exit(1)
