"""The tools, by name: what the MCP server and the CLI both call.

TOOLS only look (T0). WRITES add to the state database: notes and incident
records, never anything on the system itself. ACTIONS act on the system (T1):
safe and reversible, each a dry run unless called with dry_run=False. PLANNED
are the changes (T2): each call makes a plan that a person approves out of
band, and plan_execute runs an approved one.

`call` never raises: a bug or an unexpected state becomes an error result
that says what failed, so a client always gets an envelope back.
"""

from __future__ import annotations

import sys
import traceback
from typing import Any, Callable

from homelab import result as R
from homelab.domains import actions, changes, context, curation, governance, health
from homelab.domains import logs
from homelab.domains import media
from homelab.domains import memory, movie_enrich, movie_labels, movies, network
from homelab.domains import photo_rules, photos, review, suggest
from homelab.domains import services
from homelab.domains import storage, system, updates

TOOLS: dict[str, Callable[..., dict[str, Any]]] = {
    "system_overview": health.overview,
    "storage_status": storage.status,
    "storage_plan_recovery": storage.plan_recovery,
    "service_status": services.status,
    "launchd_jobs": services.launchd_jobs,
    "docker_containers": services.docker_containers,
    "service_logs": logs.service_logs,
    "logs_search": logs.logs_search,
    "network_check_port": network.check_port,
    "tailscale_status": network.tailscale_status,
    "power_status": system.power_status,
    "system_resources": system.resources,
    "config_get": system.config_get,
    "media_staging_list": media.staging_list,
    "media_library_stats": media.library_stats,
    "photos_stats": photos.stats,
    "updates_check": updates.check,
    "history_query": memory.history_query,
    "incident_list": memory.incident_list,
    "memory_recall": memory.memory_recall,
    "docs_search": context.docs_search,
    "runbook_get": context.runbook_get,
    "photos_albums": curation.photos_albums,
    "photos_album_profile": curation.photos_album_profile,
    "photos_unsorted": curation.photos_unsorted,
    "media_items": curation.media_items,
    # keeps what each server returned for an hour: media_fix_match applies only those
    "media_match_candidates": movies.media_match_candidates,
    "curation_rule_test": review.curation_rule_test,
    "curation_changes": review.curation_changes,
    "curation_rules": photo_rules.curation_rules,
    "audit_recent": governance.audit_recent,
    "job_status": governance.job_status,
    "job_logs": governance.job_logs,
    "job_list": governance.job_list,
    "plan_status": changes.plan_status,
    "plan_list": changes.plan_list,
}

# Tools that write to the state database (notes, incidents), never the system.
WRITES: dict[str, Callable[..., dict[str, Any]]] = {
    "incident_open": memory.incident_open,
    "incident_update": memory.incident_update,
    "incident_resolve": memory.incident_resolve,
    "memory_note": memory.memory_note,
    "memory_forget": memory.memory_forget,
}
# Tools that act on the system (T1): safe, reversible, dry_run=True by default.
ACTIONS: dict[str, Callable[..., dict[str, Any]]] = {
    "service_restart": actions.service_restart,
    "service_start": actions.service_start,
    "launchd_kickstart": actions.launchd_kickstart,
    "media_process": actions.media_process,
    "media_retry_failed": actions.media_retry_failed,
    "library_scan": actions.library_scan,
    "media_fix_match": movies.media_fix_match,
    "media_label": movie_labels.media_label,
    "media_unlabel": movie_labels.media_unlabel,
    "media_enrich": movie_enrich.media_enrich,
    "photos_run_job": actions.photos_run_job,
    "photos_backup_db": actions.photos_backup_db,
    "photos_propose": review.photos_propose,
    "curation_undo": review.curation_undo,
    "photos_album_add": photo_rules.photos_album_add,
    "photos_suggest_albums": suggest.photos_suggest_albums,
    "tailscale_serve_reconcile": actions.tailscale_serve_reconcile,
    "storage_ensure_layout": actions.storage_ensure_layout,
    "power_ensure": actions.power_ensure,
    "logs_collect": actions.logs_collect,
    "job_cancel": governance.job_cancel,
}
# Changes (T2): calling one makes a plan; a person approves it out of band
# (`homelab plan approve`), and plan_execute runs it.
PLANNED: dict[str, Callable[..., dict[str, Any]]] = {
    "service_stop": changes.service_stop,
    "config_set": changes.config_set,
    "launchd_install": changes.launchd_install,
    "photos_db_move": changes.photos_db_move,
    "updates_apply": changes.updates_apply,
    "updates_rollback": changes.updates_rollback,
    "photos_import_takeout": changes.photos_import_takeout,
    "review_apply": changes.review_apply,
    "curation_rule_save": changes.curation_rule_save,
    "plan_execute": changes.plan_execute,
}
ALL = {**TOOLS, **WRITES, **ACTIONS, **PLANNED}


def call(name: str, **kwargs: Any) -> dict[str, Any]:
    if name not in ALL:
        return R.error(f"unknown tool {name!r}")
    try:
        return ALL[name](**kwargs)
    except Exception as err:  # every failure becomes a result, never a crash
        traceback.print_exc(file=sys.stderr)
        return R.error(f"{name} failed: {type(err).__name__}: {err}")
