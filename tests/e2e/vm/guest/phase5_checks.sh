#!/usr/bin/env bash
# Phase 5 checks, INSIDE the VM, after Phase 4's: changes that wait for a
# person's approval, run for real against LaunchD and the apps.
#   - an admin token sees the changes; no tool approves or rejects;
#   - service_stop(landing): a plan, refused before approval, approved with
#     `homelab plan approve`, run once: the job is unloaded and the page stops
#     answering. service_start loads it again (the page answers after the
#     job's 150 s start delay);
#   - the approval page (/approve/<plan_id>) answers without a token, and with
#     no recipient set a plan isn't texted (when REF has homelab/notify.py);
#   - service_stop(plex): its job is unloaded before Plex quits, so neither the
#     watcher nor KeepAlive brings it back. service_start loads the job, which
#     starts Plex again (left running for Phase 2's checks);
#   - config_set on this Python (no PyYAML): a value changed after approval is
#     refused; then set, read back through config_get, and set back to default;
#   - launchd_install(snapshot): a drifted plist is put back from its template,
#     the old one kept, the job loaded again.
#
#   phase5_checks.sh REPO OUT_DIR
#
# Writes OUT_DIR/phase5/phase5.json.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=assert_vm.sh
source "$HERE/assert_vm.sh" || exit 3
set +e  # assert_vm.sh sets -e; these checks record what happens, and go on

REPO="${1:?usage: phase5_checks.sh REPO OUT_DIR}"
OUT="${2:?usage: phase5_checks.sh REPO OUT_DIR}/phase5"
mkdir -p "$OUT"
PY=/opt/homebrew/bin/python3.11
URL=http://127.0.0.1:18765/mcp
UIDN=$(id -u)
STATE="$HOME/Library/Application Support/homelab"
AGENTS="$HOME/Library/LaunchAgents"
cd "$REPO" || exit 1

mcp() { "$PY" "$HERE/mcp_actions.py" "$@"; }
code() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" || true; }
token() { "$PY" -m homelab token create "$@" | awk '/hlk_/ {print $1}'; }
field() { "$PY" -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]) or "")' "$1" "$2" 2>/dev/null; }
loaded() { launchctl print "gui/$UIDN/$1" >/dev/null 2>&1 && echo yes || echo no; }
approve() { "$PY" -m homelab plan approve "$1" --yes --note rehearsal >>"$OUT/approvals.txt" 2>&1; }
plex_running() { pgrep -f "Plex Media Server.app/Contents/MacOS/Plex Media Server" >/dev/null && echo yes || echo no; }
until_code() {  # until_code URL CODE SECONDS
    local _
    for _ in $(seq 1 "$3"); do
        [[ "$(code "$1")" == "$2" ]] && return 0
        sleep 1
    done
    return 1
}

ADMIN=$(token rehearsal-admin --scope admin)
OPS=$(token rehearsal-ops-5 --scope ops)
change() { mcp call "$URL" "$ADMIN" "$@"; }
mcp tools "$URL" "$ADMIN" >"$OUT/tools-admin.json" 2>&1

# --- service_stop(landing): a LaunchD process --------------------------------
landing_before=$(code http://127.0.0.1:8080/)
change service_stop '{"service": "landing"}' >"$OUT/landing-plan.json" 2>&1
LP=$(field "$OUT/landing-plan.json" plan_id)
change plan_execute "{\"plan_id\": \"$LP\"}" >"$OUT/landing-early.json" 2>&1
approve_page="" texted=""
if [[ -f "$REPO/homelab/notify.py" ]]; then
    # Wired in and outside the token check: without the code it says so (400),
    # where a missing route would get the token check's 401.
    approve_page=$(code "http://127.0.0.1:18765/approve/$LP")
    texted=$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1]))["data"]["plan"].get("texted"))' \
        "$OUT/landing-plan.json" 2>/dev/null)
    "$PY" -m homelab notify status >"$OUT/notify-status.txt" 2>&1
fi
landing_after_early=$(code http://127.0.0.1:8080/)
approve "$LP"
change plan_execute "{\"plan_id\": \"$LP\"}" >"$OUT/landing-run.json" 2>&1
sleep 3
landing_stopped=$(code http://127.0.0.1:8080/)
landing_loaded_stopped=$(loaded io.homelab.landing)
change plan_execute "{\"plan_id\": \"$LP\"}" >"$OUT/landing-again.json" 2>&1
mcp call "$URL" "$OPS" service_start '{"service": "landing", "dry_run": false}' \
    >"$OUT/landing-start.json" 2>&1
# The job sleeps 150 s before it serves (its plist's boot delay), on any load.
until_code http://127.0.0.1:8080/ 200 200
landing_started=$(code http://127.0.0.1:8080/)
landing_loaded_started=$(loaded io.homelab.landing)

# --- service_stop(plex): the job first, so nothing brings Plex back ----------
plex_before=$(code http://127.0.0.1:32400/identity)
change service_stop '{"service": "plex"}' >"$OUT/plex-plan.json" 2>&1
PP=$(field "$OUT/plex-plan.json" plan_id)
approve "$PP"
change plan_execute "{\"plan_id\": \"$PP\"}" >"$OUT/plex-run.json" 2>&1
PJ=$(field "$OUT/plex-run.json" job_id)
mcp wait "$URL" "$ADMIN" "$PJ" 180 >"$OUT/plex-job.json" 2>&1
sleep 90  # the job's watcher would have started it again by now; KeepAlive at once
plex_stopped=$(code http://127.0.0.1:32400/identity)
plex_running_stopped=$(plex_running)
plex_loaded_stopped=$(loaded io.homelab.plex)
mcp call "$URL" "$OPS" service_start '{"service": "plex", "dry_run": false}' \
    >"$OUT/plex-start.json" 2>&1
until_code http://127.0.0.1:32400/identity 200 180
plex_started=$(code http://127.0.0.1:32400/identity)
plex_loaded_started=$(loaded io.homelab.plex)
cp /tmp/homelab-plex.out "$OUT/plex.out" 2>/dev/null || true

# --- config_set, on a Python without PyYAML -----------------------------------
KEY=storage.tiers.warmstore.warn_pct
"$PY" -c 'import yaml' >/dev/null 2>&1 && have_yaml=true || have_yaml=false
change config_set "{\"key\": \"$KEY\", \"value\": \"90\"}" >"$OUT/config-plan.json" 2>&1
CP=$(field "$OUT/config-plan.json" plan_id)
approve "$CP"
# someone else changes it between the approval and the run
"$PY" -c 'from homelab import config; config.write_local({"storage": {"tiers": {"warmstore": {"warn_pct": 88}}}})' \
    >"$OUT/config-meanwhile.txt" 2>&1
change plan_execute "{\"plan_id\": \"$CP\"}" >"$OUT/config-changed.json" 2>&1
change config_set "{\"key\": \"$KEY\", \"value\": \"90\"}" >"$OUT/config-plan2.json" 2>&1
CP2=$(field "$OUT/config-plan2.json" plan_id)
approve "$CP2"
change plan_execute "{\"plan_id\": \"$CP2\"}" >"$OUT/config-run.json" 2>&1
cp config/homelab.local.env "$OUT/local.env" 2>/dev/null || true
mcp call "$URL" "$OPS" config_get '{"section": "storage"}' >"$OUT/config-get.json" 2>&1
change config_set "{\"key\": \"$KEY\", \"value\": \"default\"}" >"$OUT/config-plan3.json" 2>&1
CP3=$(field "$OUT/config-plan3.json" plan_id)
approve "$CP3"
change plan_execute "{\"plan_id\": \"$CP3\"}" >"$OUT/config-reset.json" 2>&1
local_files_after=$(ls config/homelab.local.yaml config/homelab.local.json config/homelab.local.env 2>/dev/null | wc -l | tr -d ' ')

# --- launchd_install(snapshot): a drifted plist put back -----------------------
PLIST="$AGENTS/io.homelab.snapshot.plist"
printf '<!-- drifted -->\n' >>"$PLIST"
change launchd_install '{"service": "snapshot"}' >"$OUT/install-plan.json" 2>&1
IP=$(field "$OUT/install-plan.json" plan_id)
approve "$IP"
change plan_execute "{\"plan_id\": \"$IP\"}" >"$OUT/install-run.json" 2>&1
IJ=$(field "$OUT/install-run.json" job_id)
mcp wait "$URL" "$ADMIN" "$IJ" 120 >"$OUT/install-job.json" 2>&1
sleep 5
drift_left=$(grep -c drifted "$PLIST" 2>/dev/null)
backup_has_drift=$(grep -c drifted "$STATE/launchd-backup/io.homelab.snapshot.plist" 2>/dev/null)
snapshot_loaded=$(loaded io.homelab.snapshot)
plutil -lint -s "$PLIST" && plist_valid=yes || plist_valid=no

"$PY" -m homelab plan list --all >"$OUT/plans.txt" 2>&1
mcp audit "$URL" "$OPS" rehearsal-admin >"$OUT/audit-admin.json" 2>&1

"$PY" - "$OUT" <<PY
import json, pathlib, sys
out = pathlib.Path(sys.argv[1])

def load(name):
    try:
        return json.loads((out / name).read_text())
    except Exception:
        return None

def text(name):
    try:
        return (out / name).read_text()
    except Exception:
        return ""

def env(name):
    e = load(name) or {}
    return {k: e.get(k) for k in ("status", "summary", "plan_id", "job_id")}

tiers = ((((load("config-get.json") or {}).get("data") or {}).get("storage") or {}).get("tiers") or {})
summary = {
    "tools": (load("tools-admin.json") or {}).get("tools"),
    "landing": {
        "before": "$landing_before", "after_early": "$landing_after_early",
        "stopped": "$landing_stopped", "loaded_stopped": "$landing_loaded_stopped",
        "started": "$landing_started", "loaded_started": "$landing_loaded_started",
        "plan": env("landing-plan.json"), "early": env("landing-early.json"),
        "run": env("landing-run.json"), "again": env("landing-again.json"),
        "start": env("landing-start.json"),
    },
    "plex": {
        "before": "$plex_before", "stopped": "$plex_stopped",
        "running_stopped": "$plex_running_stopped", "loaded_stopped": "$plex_loaded_stopped",
        "started": "$plex_started", "loaded_started": "$plex_loaded_started",
        "plan": env("plex-plan.json"), "run": env("plex-run.json"),
        "job": ((load("plex-job.json") or {}).get("job") or {}).get("state"),
        "start": env("plex-start.json"), "log": text("plex.out")[-1500:],
    },
    "approval": {
        "page": "$approve_page", "texted": "$texted",
        "notify_status": text("notify-status.txt")[-500:],
    } if "$approve_page" else None,
    "config": {
        "have_yaml": "$have_yaml" == "true",
        "changed": env("config-changed.json"), "run": env("config-run.json"),
        "local_env": text("local.env"),
        "warn_pct_read_back": (tiers.get("warmstore") or {}).get("warn_pct"),
        "reset": env("config-reset.json"), "local_files_after_reset": int("$local_files_after" or -1),
    },
    "install": {
        "plan": env("install-plan.json"),
        "steps": (((load("install-plan.json") or {}).get("data") or {}).get("plan") or {}).get("steps"),
        "job": ((load("install-job.json") or {}).get("job") or {}).get("state"),
        "drift_left": int("${drift_left:-0}" or 0), "backup_has_drift": int("${backup_has_drift:-0}" or 0),
        "loaded": "$snapshot_loaded", "plist_valid": "$plist_valid",
    },
    "approvals": text("approvals.txt")[-2000:],
    "plans": text("plans.txt")[-3000:],
    "audit": [
        {k: c.get(k) for k in ("tool", "tier", "outcome")}
        for c in ((((load("audit-admin.json") or {}).get("data") or {}).get("calls")) or [])
    ],
}
(out / "phase5.json").write_text(json.dumps(summary, indent=2))
print(json.dumps({k: v for k, v in summary.items() if k not in ("tools", "plans", "audit")}, indent=2)[:6000])
PY
