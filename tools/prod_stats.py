"""Read-only numbers about the running bot: usage, latency, which OCR engine
answered, errors, cost, how long the container stays warm and how long a cold
start takes.

Why it exists: in 2026 a trigger sent most pages to the LLM engine instead of
Azure Read for six months and nobody saw it, because finding out took a dozen
hand-written queries. These are those queries, kept in one place.

It only reads (App Insights, Log Analytics, Azure Monitor metrics, Cost Management)
through the `az` CLI, so it needs `az login` and nothing else. User ids never appear in the
output: counts only, and ids inside error messages are masked. Log text goes through
tools/redact.py first, so a token or a key in a log line is not printed either.

Usage:
    python tools/prod_stats.py usage   [--env prod|dev] [--days 30]
    python tools/prod_stats.py latency
    python tools/prod_stats.py engine      # Azure Read vs LLM, per day
    python tools/prod_stats.py errors
    python tools/prod_stats.py warm        # cold starts and replica hours vs the free grant
    python tools/prod_stats.py starts      # each cold start: image size, pull time, time to start
    python tools/prod_stats.py cost        # by service and meter, this month and the previous one
    python tools/prod_stats.py logs [--tail 80] [--grep REGEX]   # the container's console log, masked
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import redact  # noqa: E402

RESOURCE_GROUP = os.environ.get("YONCHEE_RG", "younchee-bot-rg")
APP_INSIGHTS = os.environ.get("YONCHEE_APPINSIGHTS", "yonchee-app-insights")
ENVIRONMENT = os.environ.get("YONCHEE_ENVIRONMENT", "yonchee-env")
APP_NAME = "yonchee-bot-{env}"

# Consumption plan free grant, per subscription per month (learn.microsoft.com,
# "Billing in Azure Container Apps", read 2026-12-28).
FREE_VCPU_SECONDS = 180_000
FREE_GIB_SECONDS = 360_000

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def az(*args, body=None, retries=3):
    """Run `az` and return parsed JSON. A request body goes through a file:
    `az` is a batch file on Windows and cmd.exe mangles quotes and pipes in KQL.
    Cost Management answers 429 after a few calls in a row, so that one is retried."""
    exe = shutil.which("az")
    if not exe:
        sys.exit("az CLI not found. Install it and run `az login`.")
    cmd = [exe, *args, "-o", "json"]
    tmp = out_file = None
    try:
        if args and args[0] == "rest":
            # Piped az output goes through the console code page on Windows and
            # silently loses Cyrillic (language names); a file keeps UTF-8.
            out_file = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
            out_file.close()
            cmd += ["--output-file", out_file.name]
        if body is not None:
            tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
            json.dump(body, tmp)
            tmp.close()
            cmd += ["--body", "@" + tmp.name]
        for attempt in range(retries):
            run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace")
            if run.returncode == 0 or "Too Many Requests" not in run.stderr:
                break
            if attempt < retries - 1:
                time.sleep(30 * (attempt + 1))
        text = run.stdout
        if out_file and run.returncode == 0:
            with open(out_file.name, encoding="utf-8") as f:
                text = f.read()
    finally:
        for f in (tmp, out_file):
            if f and os.path.exists(f.name):
                os.unlink(f.name)
    if run.returncode != 0:
        sys.exit(f"az {' '.join(args[:3])} failed:\n{run.stderr.strip()[:800]}")
    return json.loads(text) if text.strip() else None


_cache = {}


def subscription_id():
    if "sub" not in _cache:
        _cache["sub"] = az("account", "show")["id"]
    return _cache["sub"]


def kql(query):
    """Rows of an App Insights query."""
    if "app_id" not in _cache:
        _cache["app_id"] = az(
            "resource", "show", "-g", RESOURCE_GROUP, "-n", APP_INSIGHTS,
            "--resource-type", "microsoft.insights/components")["properties"]["AppId"]
    out = az("rest", "--method", "post",
             "--url", f"https://api.applicationinsights.io/v1/apps/{_cache['app_id']}/query",
             "--resource", "https://api.applicationinsights.io", body={"query": query})
    return out["tables"][0]["rows"]


def logs_kql(query):
    """Rows of a query against the Log Analytics workspace of the Container Apps
    environment: container events (scheduled, image pulled, started) are there,
    not in App Insights."""
    if "workspace" not in _cache:
        _cache["workspace"] = az(
            "containerapp", "env", "show", "-g", RESOURCE_GROUP, "-n", ENVIRONMENT, "--query",
            "properties.appLogsConfiguration.logAnalyticsConfiguration.customerId")
    out = az("rest", "--method", "post",
             "--url", f"https://api.loganalytics.io/v1/workspaces/{_cache['workspace']}/query",
             "--resource", "https://api.loganalytics.io", body={"query": query})
    return out["tables"][0]["rows"]


def metric(resource_id, name, days, interval, aggregation):
    """[(timestamp, value)] of an Azure Monitor metric, empty buckets skipped."""
    end = datetime.now(timezone.utc)
    # From midnight UTC: buckets start at the start time, and daily buckets that
    # begin mid-day can't be compared with per-day request counts.
    start = (end - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    out = az("monitor", "metrics", "list", "--resource", resource_id, "--metric", name,
             "--interval", interval, "--aggregation", aggregation,
             "--start-time", start.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "--end-time", end.strftime("%Y-%m-%dT%H:%M:%SZ"))
    key = aggregation.lower()
    series = (out.get("value") or [{}])[0].get("timeseries") or []
    return [(p["timeStamp"], p[key]) for s in series for p in s.get("data", [])
            if p.get(key) is not None]


def table(headers, rows):
    if not rows:
        print("(no data)")
        return
    cells = [[("" if v is None else str(v)) for v in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    for r in cells:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)))


# Neural voices on the paid (S0) Speech resource, per the Azure price list on
# 2026-12-30. The free (F0) resource gives 0.5 million characters a month.
SPEECH_USD_PER_MILLION_CHARS = 15
PAID_TIER = "tostring(d.speech_tier) != 'free'"


def usage_filter(env, days):
    return (f"traces | where timestamp >= startofday(ago({days}d)) | where message == 'UsageMetrics' "
            f"| extend d = customDimensions | where tostring(d.bot_env) == '{env}' ")


def cmd_usage(env, days):
    rows = kql(usage_filter(env, days) +
               "| summarize requests=count(), ok=countif(tostring(d.status)=='success'), "
               "failed=countif(tostring(d.status)=='failure'), users=dcount(tostring(d.user_id)), "
               "chars=sum(toint(d.tts_chars)), "
               # Rows written before the free resource existed carry no tier: they were paid.
               f"paid=sumif(toint(d.tts_chars), {PAID_TIER}), "
               # The free resource was asked and failed: its key, its region, or its limits.
               "free_refused=countif(tostring(d.speech_tier) == 'fallback') "
               "by day=format_datetime(startofday(timestamp),'yyyy-MM-dd') | order by day asc")
    table(["day", "requests", "ok", "failed", "users", "tts_chars", "paid_chars", "free_refused"], rows)
    chars, paid = sum(r[5] or 0 for r in rows), sum(r[6] or 0 for r in rows)
    refused = sum(r[7] or 0 for r in rows)
    print(f"\ntotal: {sum(r[1] for r in rows)} requests, {chars} characters "
          f"to speech in {days} days ({env}), {paid} of them on the paid resource "
          f"(at least ${paid * SPEECH_USD_PER_MILLION_CHARS / 1e6:.2f}: Azure counts the "
          f"characters of the cleaned text, and `cost` has the bill)")
    if refused:
        print(f"the free Speech resource refused {refused} requests: look for "
              f"'The free Speech resource failed' in the container log")


def cmd_latency(env, days):
    rows = kql(usage_filter(env, days) + "| where tostring(d.status)=='success' "
               "| summarize n=count(), p50=percentile(toint(d.duration_ms),50), "
               "p95=percentile(toint(d.duration_ms),95), queue_p50=percentile(toint(d.queue_ms),50), "
               "queue_p95=percentile(toint(d.queue_ms),95) by engine=tostring(d.ocr_engine)")
    table(["ocr_engine", "n", "p50_ms", "p95_ms", "queue_p50_ms", "queue_p95_ms"], rows)
    print("\nduration = from the handler start to the voice message sent; "
          "queue = how long the message waited before that (cold start, or an earlier "
          "update still in work: updates are handled one at a time).")


def cmd_engine(env, days):
    rows = kql(usage_filter(env, days) +
               "| summarize requests=count(), read=countif(tostring(d.ocr_engine)=='read'), "
               "llm=countif(tostring(d.ocr_engine)=='llm'), "
               "asked=countif(isnotempty(tostring(d.rescue_reason))) "
               "by day=format_datetime(startofday(timestamp),'yyyy-MM-dd') | order by day asc")
    table(["day", "requests", "read", "llm", "llm_asked"], rows)
    total = sum(r[1] for r in rows)
    print(f"\n{total} bot requests ({env}) in {days} days.")
    print("Azure Read should answer almost everything: the LLM (Claude) is for scripts "
          "Read can't read.")
    reasons = kql(usage_filter(env, days) + "| where isnotempty(tostring(d.rescue_reason)) "
                  "| summarize n=count() by reason=tostring(d.rescue_reason), "
                  "engine=tostring(d.ocr_engine) | order by n desc")
    if reasons:
        print()
        table(["rescue_reason", "answered_by", "n"], reasons)


def _mask(text):
    """Log text that may be printed: secrets hidden first, then Telegram ids (any
    long number). The older version knew only the numbers: it turned a bot token
    into `#:<the secret half>`, which is how a token got into a chat on 2026-12-30."""
    if "redactor" not in _cache:
        _cache["redactor"] = redact.Redactor(project_dir=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return re.sub(r"(?<![\d.])\d{6,}", "#", _cache["redactor"].text(text))


def cmd_errors(env, days):
    rows = kql(usage_filter(env, days) + "| where tostring(d.status)=='failure' "
               "| summarize n=count(), last_seen=format_datetime(max(timestamp),'yyyy-MM-dd HH:mm') "
               "by reason=tostring(d.reason) | order by n desc")
    print("failed requests by reason:")
    table(["reason", "n", "last_utc"], rows)
    rows = kql(f"traces | where timestamp > ago({days}d) | where severityLevel >= 3 "
               f"| where cloud_RoleInstance has 'bot-{env}' "
               "| summarize n=count(), last_seen=format_datetime(max(timestamp),'yyyy-MM-dd HH:mm') "
               "by msg=substring(message, 0, 110) | order by n desc | take 15")
    print("\nerror log lines:")
    table(["n", "last_utc", "message"], [[n, last, _mask(msg.replace("\n", " "))] for msg, n, last in rows])


def az_text(*args):
    """Run `az` for plain text (a log). Returns the exit code and stdout with stderr."""
    exe = shutil.which("az")
    if not exe:
        sys.exit("az CLI not found. Install it and run `az login`.")
    run = subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return run.returncode, run.stdout + run.stderr


def cmd_logs(env, tail, grep):
    """The console log of the running container. This is the only way a log line
    should reach a terminal or a chat: masked here, whatever the exit code, so
    nobody has to remember a mask of their own. Non-Latin text may come out
    mangled: `az` prints through the console code page on Windows."""
    code, text = az_text("containerapp", "logs", "show", "-g", RESOURCE_GROUP,
                         "-n", APP_NAME.format(env=env), "--tail", str(tail), "--format", "text")
    lines = _mask(text).splitlines()
    if grep:
        wanted = re.compile(grep)
        lines = [line for line in lines if wanted.search(line)]
    print("\n".join(lines) if lines else "(no lines)")
    if code:
        sys.exit(f"az containerapp logs show exited with {code}")


def cmd_warm(env, days):
    rows = kql(f"traces | where timestamp > ago({days}d) "
               f"| where cloud_RoleInstance has 'bot-{env}' "
               "| summarize starts=countif(message startswith 'Starting in webhook mode'), "
               "requests=countif(message == 'UsageMetrics')")
    starts, requests = rows[0] if rows else (0, 0)
    app = az("containerapp", "show", "-g", RESOURCE_GROUP, "-n", APP_NAME.format(env=env),
             "--query", "{id:id, cpu:properties.template.containers[0].resources.cpu, "
                        "mem:properties.template.containers[0].resources.memory, "
                        "scale:properties.template.scale}")
    hours = sum(v for _, v in metric(app["id"], "Replicas", days, "PT1H", "Average"))
    cpu = float(app["cpu"])
    mem = float(str(app["mem"]).replace("Gi", ""))
    scale = app["scale"] or {}
    print(f"{env}: {requests} requests, {starts} container starts in {days} days")
    print(f"scale: min {scale.get('minReplicas')}, max {scale.get('maxReplicas')}, "
          f"cooldown {scale.get('cooldownPeriod')} s; replica {cpu} vCPU / {mem} GiB")
    print(f"replica hours: {hours:.1f}  ->  {hours * 3600 * cpu:,.0f} vCPU-s "
          f"(free {FREE_VCPU_SECONDS:,} per month), {hours * 3600 * mem:,.0f} GiB-s "
          f"(free {FREE_GIB_SECONDS:,} per month)")
    print("The free grant is per subscription per calendar month and shared by all container apps.")


def _median(values):
    values = sorted(values)
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def cold_starts(env, days):
    """One dict per replica that started: when it was given a node, how long the
    image pull took, how big the image is and when the container started."""
    rows = logs_kql(
        f"ContainerAppSystemLogs_CL | where TimeGenerated > ago({days}d) "
        f"| where ContainerAppName_s == '{APP_NAME.format(env=env)}' "
        "| where Reason_s in ('AssigningReplica', 'PulledImage', 'ContainerStarted') "
        "| project TimeGenerated, Reason_s, Log_s, ReplicaName_s | order by TimeGenerated asc")
    starts = {}
    for stamp, reason, log, replica in rows:
        log = log or ""
        if reason == "AssigningReplica":
            m = re.search(r"Replica '([^']+)'", log)
            replica = m.group(1) if m else replica
        if not replica:
            continue
        one = starts.setdefault(replica, {"replica": replica})
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if reason == "AssigningReplica":
            one.setdefault("scheduled", when)
        elif reason == "ContainerStarted":
            one.setdefault("started", when)
        elif reason == "PulledImage":
            one["pull_log"] = log
            m = re.search(r'image "([^"]+)" in (\S+?)\.? Image size: (\d+) bytes', log)
            seconds = _go_seconds(m.group(2)) if m else None
            if seconds is not None:
                one["image"] = m.group(1)
                one["pull_s"] = seconds
                one["image_mb"] = int(m.group(3)) / 1e6
    return [s for s in starts.values() if "started" in s]


def _go_seconds(text):
    """Seconds from a duration the way Kubernetes prints it: 850ms, 12.4s, 1m2.5s,
    1h0m3s. None when the text is something else."""
    parts = re.findall(r"([0-9.]+)(h|ms|m|s)", text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return None
    unit = {"h": 3600, "m": 60, "s": 1, "ms": 0.001}
    try:
        return sum(float(n) * unit[u] for n, u in parts)
    except ValueError:
        return None


def cmd_starts(env, days):
    starts = cold_starts(env, days)
    rows = []
    for s in starts:
        image = s.get("image", "")
        registry = "ghcr" if image.startswith("ghcr.io/") else "acr" if "azurecr.io/" in image else "?"
        revision = re.sub(r"-[a-z0-9]+-[a-z0-9]+$", "", s["replica"]).split("--")[-1]
        total = (s["started"] - s["scheduled"]).total_seconds() if "scheduled" in s else None
        s["registry"], s["total_s"] = registry, total
        rows.append([s["started"].strftime("%Y-%m-%d %H:%M"), revision, registry,
                     f"{s['image_mb']:.0f}" if "image_mb" in s else "",
                     f"{s['pull_s']:.1f}" if "pull_s" in s
                     else "unparsed" if "pull_log" in s else "cached",
                     f"{total:.0f}" if total is not None else ""])
    table(["started_utc", "revision", "registry", "image_mb", "pull_s", "node_to_start_s"], rows)
    print()
    for registry in sorted({s["registry"] for s in starts}):
        mine = [s for s in starts if s["registry"] == registry]
        pulls = [s["pull_s"] for s in mine if "pull_s" in s]
        totals = [s["total_s"] for s in mine if s["total_s"] is not None]
        if pulls:
            to_start = f"{_median(totals):.0f} s" if totals else "unknown"
            print(f"{registry}: {len(mine)} starts, image pull median {_median(pulls):.1f} s "
                  f"(max {max(pulls):.1f}), node to container start median {to_start}")
    unparsed = sum(1 for s in starts if "pull_log" in s and "pull_s" not in s)
    if unparsed:
        print(f"{unparsed} pull line(s) were not understood and are left out of the medians: "
              "look at them before trusting the numbers.")
    print("node_to_start = from the replica getting a node to the container starting; the "
          "request has waited a few seconds more before that, and the bot needs 1-2 s to come up. "
          "`latency` shows the whole wait as queue.")


def cmd_cost(env, days):
    today = datetime.now(timezone.utc)
    first_prev = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    out = az("rest", "--method", "post", "--url",
             f"https://management.azure.com/subscriptions/{subscription_id()}/resourceGroups/"
             f"{RESOURCE_GROUP}/providers/Microsoft.CostManagement/query?api-version=2023-11-01",
             body={"type": "ActualCost", "timeframe": "Custom",
                   "timePeriod": {"from": first_prev.strftime("%Y-%m-%dT00:00:00Z"),
                                  "to": today.strftime("%Y-%m-%dT23:59:59Z")},
                   "dataset": {"granularity": "Monthly",
                               "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
                               "grouping": [{"type": "Dimension", "name": "ServiceName"},
                                            {"type": "Dimension", "name": "Meter"}]}})
    months = {}
    for cost, month, service, meter, currency in out["properties"]["rows"]:
        months.setdefault(str(month)[:7], []).append((service, meter, cost, currency))
    for month in sorted(months):
        items = sorted(months[month], key=lambda x: -x[2])
        print(f"{month}: {sum(i[2] for i in items):.2f} {items[0][3]}")
        table(["service", "meter", "cost"],
              [[s, m, f"{c:.2f}"] for s, m, c, _ in items if c >= 0.005])
        print()
    print("The whole resource group: dev and prod together.")


COMMANDS = {"usage": cmd_usage, "latency": cmd_latency, "engine": cmd_engine,
            "errors": cmd_errors, "warm": cmd_warm, "starts": cmd_starts, "cost": cmd_cost}


def main():
    ap = argparse.ArgumentParser(description="Read-only stats for the Yonchee bot.")
    ap.add_argument("command", choices=sorted([*COMMANDS, "logs"]))
    ap.add_argument("--env", choices=["prod", "dev"], default="prod")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--tail", type=int, default=80, help="logs: how many of the last lines (300 at most)")
    ap.add_argument("--grep", help="logs: print only the lines that match this regular expression")
    args = ap.parse_args()
    if args.command == "logs":
        cmd_logs(args.env, args.tail, args.grep)
    else:
        COMMANDS[args.command](args.env, args.days)


if __name__ == "__main__":
    main()
