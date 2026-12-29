"""Read-only numbers about the running bot: usage, latency, which OCR engine
answered, errors, cost and how long the container stays warm.

Why it exists: in 2026 a trigger sent most pages to the LLM engine instead of
Azure Read for six months and nobody saw it, because finding out took a dozen
hand-written queries. These are those queries, kept in one place.

It only reads (App Insights, Azure Monitor metrics, Cost Management) through the
`az` CLI, so it needs `az login` and nothing else. User ids never appear in the
output: counts only, and ids inside error messages are masked.

Usage:
    python tools/prod_stats.py usage   [--env prod|dev] [--days 30]
    python tools/prod_stats.py latency
    python tools/prod_stats.py engine      # Azure Read vs LLM, per day
    python tools/prod_stats.py errors
    python tools/prod_stats.py warm        # cold starts and replica hours vs the free grant
    python tools/prod_stats.py cost        # by service, this month and the previous one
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

RESOURCE_GROUP = os.environ.get("YONCHEE_RG", "younchee-bot-rg")
APP_INSIGHTS = os.environ.get("YONCHEE_APPINSIGHTS", "yonchee-app-insights")
OPENAI_ACCOUNT = os.environ.get("YONCHEE_OPENAI", "yonchee-openai")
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


def usage_filter(env, days):
    return (f"traces | where timestamp >= startofday(ago({days}d)) | where message == 'UsageMetrics' "
            f"| extend d = customDimensions | where tostring(d.bot_env) == '{env}' ")


def cmd_usage(env, days):
    rows = kql(usage_filter(env, days) +
               "| summarize requests=count(), ok=countif(tostring(d.status)=='success'), "
               "failed=countif(tostring(d.status)=='failure'), users=dcount(tostring(d.user_id)), "
               "chars=sum(toint(d.tts_chars)) "
               "by day=format_datetime(startofday(timestamp),'yyyy-MM-dd') | order by day asc")
    table(["day", "requests", "ok", "failed", "users", "tts_chars"], rows)
    print(f"\ntotal: {sum(r[1] for r in rows)} requests, {sum(r[5] or 0 for r in rows)} characters "
          f"to speech in {days} days ({env})")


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
    rid = (f"/subscriptions/{subscription_id()}/resourceGroups/{RESOURCE_GROUP}"
           f"/providers/Microsoft.CognitiveServices/accounts/{OPENAI_ACCOUNT}")
    # The fallback reader was gpt-4.1-mini on Azure OpenAI until the switch to
    # Claude (2026-12-29). The column stays to show that nothing calls it any more;
    # once the resource is deleted the metric is simply absent.
    try:
        aoai = {ts[:10]: int(v)
                for ts, v in metric(rid, "AzureOpenAIRequests", days, "P1D", "Total") if v}
    except SystemExit:
        aoai = {}
    days_seen = sorted({r[0] for r in rows} | set(aoai))
    by_day = {r[0]: r for r in rows}
    table(["day", "requests", "read", "llm", "llm_asked", "azure_openai_calls"],
          [[d, *(by_day[d][1:] if d in by_day else [0, 0, 0, 0]), aoai.get(d, 0)] for d in days_seen])
    total = sum(r[1] for r in rows)
    calls = sum(aoai.values())
    print(f"\n{total} bot requests ({env}), {calls} calls to the old Azure OpenAI fallback "
          f"(dev and prod share the resource; expected 0) in {days} days.")
    print("Azure Read should answer almost everything: the LLM (Claude) is for scripts "
          "Read can't read.")
    reasons = kql(usage_filter(env, days) + "| where isnotempty(tostring(d.rescue_reason)) "
                  "| summarize n=count() by reason=tostring(d.rescue_reason), "
                  "engine=tostring(d.ocr_engine) | order by n desc")
    if reasons:
        print()
        table(["rescue_reason", "answered_by", "n"], reasons)


def _mask(text):
    return re.sub(r"\d{6,}", "#", text)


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
                               "grouping": [{"type": "Dimension", "name": "ServiceName"}]}})
    months = {}
    for cost, month, service, currency in out["properties"]["rows"]:
        months.setdefault(str(month)[:7], []).append((service, cost, currency))
    for month in sorted(months):
        items = sorted(months[month], key=lambda x: -x[1])
        print(f"{month}: {sum(c for _, c, _ in items):.2f} {items[0][2]}")
        table(["service", "cost"], [[s, f"{c:.2f}"] for s, c, _ in items if c >= 0.005])
        print()
    print("The whole resource group: dev and prod together.")


COMMANDS = {"usage": cmd_usage, "latency": cmd_latency, "engine": cmd_engine,
            "errors": cmd_errors, "warm": cmd_warm, "cost": cmd_cost}


def main():
    ap = argparse.ArgumentParser(description="Read-only stats for the Yonchee bot.")
    ap.add_argument("command", choices=sorted(COMMANDS))
    ap.add_argument("--env", choices=["prod", "dev"], default="prod")
    ap.add_argument("--days", type=int, default=30)
    args = ap.parse_args()
    COMMANDS[args.command](args.env, args.days)


if __name__ == "__main__":
    main()
