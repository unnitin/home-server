#!/usr/bin/env bash
# Phase 4 checks, INSIDE the VM, after Phase 3's (which install the sudo rule):
#   - io.homelab.ollama runs `ollama serve` on 127.0.0.1:11434 (when the
#     rehearsal could copy Ollama in; no model is pulled: the evals measured it);
#   - the harness runs on the VM's own Python 3.11, with nothing installed:
#     `agent check` reaches the server and Ollama;
#   - the toolsets: a core token sees core's tools, a core_ops ops token adds
#     the everyday actions;
#   - the weekly job under LaunchD: its observe token from the Keychain, the
#     memory guard, the facts, and the report in the state dir (warmstore is
#     offline in the VM, as on the mini), with no model to summarize;
#   - io.homelab.powermgmt puts a drifted setting back itself, with the rule.
#
#   VM_PASSWORD=… phase4_checks.sh REPO OUT_DIR
#
# Writes OUT_DIR/phase4/phase4.json. Uses the base image's public password for
# sudo; this is a disposable VM.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=assert_vm.sh
source "$HERE/assert_vm.sh" || exit 3
set +e  # assert_vm.sh sets -e; these checks record exit codes, and go on

REPO="${1:?usage: phase4_checks.sh REPO OUT_DIR}"
OUT="${2:?usage: phase4_checks.sh REPO OUT_DIR}/phase4"
mkdir -p "$OUT"
PY=/opt/homebrew/bin/python3.11
URL=http://127.0.0.1:18765/mcp
UIDN=$(id -u)
PW="${VM_PASSWORD:-admin}"
STATE="$HOME/Library/Application Support/homelab"
cd "$REPO" || exit 1

mcp() { "$PY" "$HERE/mcp_actions.py" "$@"; }
code() { curl -s -o /dev/null -m 10 -w '%{http_code}' "$@" || true; }
token() { "$PY" -m homelab token create "$@" | awk '/hlk_/ {print $1}'; }
last_exit() { launchctl print "gui/$UIDN/io.homelab.$1" 2>/dev/null | awk -F' = ' '/last exit code/ {print $2; exit}'; }

# --- Ollama ---------------------------------------------------------------
ollama_installed=false
[[ -x /opt/homebrew/opt/ollama/bin/ollama ]] && ollama_installed=true
for _ in $(seq 1 20); do
    [[ "$(code http://127.0.0.1:11434/api/version)" == 200 ]] && break
    sleep 3
done
ollama_http=$(code http://127.0.0.1:11434/api/version)
ollama_listen=$(lsof -nP -iTCP:11434 -sTCP:LISTEN 2>/dev/null | awk 'NR > 1 {print $9}' | sort -u | tr '\n' ' ')

# --- the harness on this Python, and the toolsets -------------------------
CORE=$(token rehearsal-core --scope observe --toolset core)
CORE_OPS=$(token rehearsal-core-ops --scope ops --toolset core_ops)
HOMELAB_SECRET_MCP_TOKEN="$CORE" "$PY" -m agent check --profile local \
    >"$OUT/agent-check.txt" 2>&1
agent_check_rc=$?
mcp tools "$URL" "$CORE" >"$OUT/tools-core.json" 2>&1
mcp tools "$URL" "$CORE_OPS" >"$OUT/tools-core-ops.json" 2>&1
"$PY" -c 'import json; p = json.load(open("config/policy.json")); print(json.dumps(p["toolsets"]))' \
    >"$OUT/toolsets.json" 2>&1

# --- the weekly job, under LaunchD ----------------------------------------
WEEKLY=$(token agent-weekly --scope observe)
printf '%s\n' "$WEEKLY" | "$PY" -m homelab secrets set agent_weekly_token \
    >"$OUT/secret-set.txt" 2>&1
secret_rc=$?
"$PY" -m homelab guard >"$OUT/guard.txt" 2>&1
guard_rc=$?
before=$(ls "$STATE/agent" 2>/dev/null | wc -l | tr -d ' ')
launchctl kickstart "gui/$UIDN/io.homelab.weekly" >"$OUT/weekly-kickstart.txt" 2>&1
report=""
for _ in $(seq 1 100); do  # up to 5 minutes: the facts take seconds
    report=$(ls -t "$STATE"/agent/weekly_maintenance-*.md 2>/dev/null | head -1)
    now=$(ls "$STATE/agent" 2>/dev/null | wc -l | tr -d ' ')
    if [[ -n "$report" && "$now" -gt "$before" ]] && ! pgrep -f 'agent run weekly_maintenance' >/dev/null; then
        break
    fi
    sleep 3
done
weekly_exit=$(last_exit weekly)
[[ -n "$report" ]] && cp "$report" "$OUT/weekly-report.md"
cp /tmp/homelab-weekly.err "$OUT/weekly.err" 2>/dev/null || true
cp /tmp/homelab-weekly.out "$OUT/weekly.out" 2>/dev/null || true
OPS=$(token rehearsal-ops-4 --scope ops)
mcp audit "$URL" "$OPS" agent-weekly >"$OUT/audit-weekly.json" 2>&1

# --- io.homelab.powermgmt fixes drift itself -------------------------------
printf '%s\n' "$PW" | sudo -S -p '' pmset -a displaysleep 9 >/dev/null 2>&1
sudo -k
drifted=$(pmset -g | awk '$1 == "displaysleep" {print $2}')
launchctl kickstart -k "gui/$UIDN/io.homelab.powermgmt" >"$OUT/powermgmt-kickstart.txt" 2>&1
for _ in $(seq 1 20); do
    [[ "$(pmset -g | awk '$1 == "displaysleep" {print $2}')" == 1 ]] && break
    sleep 3
done
displaysleep_after=$(pmset -g | awk '$1 == "displaysleep" {print $2}')
power_exit=$(last_exit powermgmt)
bash scripts/core/ensure_power_settings.sh --check >"$OUT/power-check.txt" 2>&1
power_check_rc=$?
cp /tmp/homelab-powermgmt.out "$OUT/powermgmt.out" 2>/dev/null || true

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

summary = {
    "ollama": {"installed": "$ollama_installed" == "true", "version_http": "$ollama_http",
               "listening": "$ollama_listen".split()},
    "agent_check": {"rc": int("$agent_check_rc" or 1), "output": text("agent-check.txt")[-1500:]},
    "toolsets": load("toolsets.json"),
    "tools": {"core": (load("tools-core.json") or {}).get("tools"),
              "core_ops": (load("tools-core-ops.json") or {}).get("tools")},
    "weekly": {"secret_rc": int("$secret_rc" or 1), "secret_output": text("secret-set.txt")[-500:],
               "guard_rc": int("$guard_rc" or 1), "guard": text("guard.txt")[-800:],
               "report_path": "$report", "report": text("weekly-report.md")[:6000],
               "last_exit": "$weekly_exit", "stderr": text("weekly.err")[-1500:],
               "audit": load("audit-weekly.json")},
    "powermgmt": {"drifted_to": "$drifted", "displaysleep_after": "$displaysleep_after",
                  "last_exit": "$power_exit", "check_rc": int("$power_check_rc" or 1),
                  "log": text("powermgmt.out")[-1500:]},
}
(out / "phase4.json").write_text(json.dumps(summary, indent=2))
print(json.dumps({k: v for k, v in summary.items() if k not in ("toolsets", "tools")}, indent=2)[:5000])
PY
