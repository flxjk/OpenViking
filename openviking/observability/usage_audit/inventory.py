# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd.
# SPDX-License-Identifier: AGPL-3.0
"""Context inventory provider for product dashboard counts."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openviking.core.namespace import canonical_user_root
from openviking.observability.usage_audit.file_inventory import file_count
from openviking.observability.usage_audit.skill_inventory import readable_skill_count
from openviking.pyagfs.exceptions import AGFSNotFoundError
from openviking.server.identity import RequestContext
from openviking_cli.exceptions import NotFoundError, PermissionDeniedError

logger = logging.getLogger(__name__)
MAX_CACHED_IDENTITIES = 256

def _catalog_coverage(ctx: RequestContext) -> dict | None:
    directory = os.environ.get("RHEX_OPENVIKING_CONTEXT_CATALOG")
    if not directory:
        return None
    identity = [ctx.account_id, ctx.user.user_id]
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    root = Path(directory)
    path = root / key / "coverage.json"
    try:
        if not root.is_absolute() or path.resolve() != path or path.stat().st_size > 32768:
            return {"status": "unavailable"}
        record = json.loads(path.read_bytes())
        if record["schema"] != "rhex.openviking.context-coverage/1" or [record["account"], record["user"]] != identity:
            return {"status": "unavailable"}
        previous = record.get("lastCompleteAt")
        freshness = {"lastCompleteAt": previous} if isinstance(previous, str) and datetime.fromisoformat(previous).tzinfo else {}
        if record.get("status") in ("updating", "unavailable"):
            return {"status": record["status"], **freshness}
        stages = ("candidates", "eligible", "published", "retrieved", "used")
        counts = {}
        for kind in ("skill", "experience", "rule", "emitter"):
            row = record["counts"][kind]
            counts[kind] = {}
            for stage in stages:
                value = row[stage]
                if value is not None and (type(value) is not int or value < 0):
                    return {"status": "unavailable"}
                counts[kind][stage] = value
        observed = record["observedAt"]
        if not isinstance(observed, str) or not datetime.fromisoformat(observed).tzinfo:
            return {"status": "unavailable"}
        incomplete = record.get("incomplete", [])
        if not isinstance(incomplete, list) or not all(kind in counts for kind in incomplete):
            return {"status": "unavailable"}
        summary = {"status": "partial" if incomplete else "available", "observedAt": observed, "counts": counts,
                   "incomplete": incomplete, **freshness}
        for field in ("observedTasks", "tasksWithoutSource"):
            value = record.get(field)
            if type(value) is int and value >= 0:
                summary[field] = value
        for field, names in (("experienceSources", ("reviewedCases", "workingEpisodes")),
                             ("metaQualification", ("descriptors", "compilerEmitters", "reviewedGoldens"))):
            values = record.get(field, {})
            if isinstance(values, dict) and all(type(values.get(name)) is int and values[name] >= 0 for name in names):
                summary[field] = {name: values[name] for name in names}
                if field == "metaQualification" and ("savedHookBaselines" in values or "executedHookBaselines" in values):
                    saved, executed = values.get("savedHookBaselines"), values.get("executedHookBaselines")
                    if type(saved) is not int or type(executed) is not int or not 0 <= executed <= saved <= values["descriptors"]:
                        return {"status": "unavailable"}
                    summary[field].update(savedHookBaselines=saved, executedHookBaselines=executed)
        excluded = record.get("excludedCounts", {})
        if isinstance(excluded, dict):
            summary["excludedCounts"] = {kind: excluded[kind] for kind in counts
                                         if type(excluded.get(kind)) is int and excluded[kind] >= 0}
        issues = record.get("problems", {})
        reasons = ("sourceUnavailable", "withdrawn", "versionMismatch", "incompatible", "notPublished", "needsReview")
        if isinstance(issues, dict):
            summary["problems"] = {key: issues[key] for key in reasons if type(issues.get(key)) is int and issues[key] > 0}
        return summary
    except FileNotFoundError:
        return {"status": "unobserved"}
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "unavailable"}


POLYGLOT_SCHEMA = "rhex.openviking.polyglot-inventory/1"
POLYGLOT_LIMIT = 262144
POLYGLOT_KINDS = ("emitter", "typekit", "alloy", "meta", "mcp-tool", "mcp-event")


def _measured(value) -> bool:
    return type(value) is int and value >= 0


def _polyglot_sections(record) -> dict:
    summary: dict = {"schema": POLYGLOT_SCHEMA, "observedAt": record["observedAt"]}
    sources = record.get("sources")
    if isinstance(sources, list) and all(
            isinstance(row, dict) and isinstance(row.get("path"), str) and isinstance(row.get("ok"), bool)
            and (row["ok"] is False
                 or isinstance(row.get("digest"), str) and len(row["digest"]) == 64
                 and all(ch in "0123456789abcdef" for ch in row["digest"]))
            for row in sources):
        summary["sources"] = sources
    components = record.get("components")
    if (isinstance(components, dict) and _measured(components.get("total"))
            and isinstance(components.get("counts"), dict)
            and all(_measured(components["counts"].get(kind)) for kind in POLYGLOT_KINDS)
            and sum(components["counts"][kind] for kind in POLYGLOT_KINDS) == components["total"]):
        summary["components"] = {"total": components["total"],
                                 "counts": {kind: components["counts"][kind] for kind in POLYGLOT_KINDS}}
    targets = record.get("targets")
    if (isinstance(targets, dict) and _measured(targets.get("declared")) and _measured(targets.get("passed"))
            and _measured(targets.get("failed")) and _measured(targets.get("emitters")) and targets["declared"] > 0
            and targets["passed"] + targets["failed"] == targets["declared"]
            and isinstance(targets.get("rows"), list) and len(targets["rows"]) == targets["declared"]
            and all(isinstance(row, dict) and isinstance(row.get("target"), str) and isinstance(row.get("kitPath"), str)
                    and row.get("ownerKind") in ("kit", "emitter") and row.get("status") in ("PASS", "FAIL")
                    and _measured(row.get("fileCount")) for row in targets["rows"])):
        summary["targets"] = {"declared": targets["declared"], "passed": targets["passed"], "failed": targets["failed"],
                              "emitters": targets["emitters"],
                              "rows": [{key: row[key] for key in ("target", "ownerKind", "kitPath", "fileCount", "status")}
                                       | ({"blockerCode": row["blockerCode"]} if isinstance(row.get("blockerCode"), str) else {})
                                       for row in targets["rows"]]}
    emitters = record.get("emitters")
    if (isinstance(emitters, dict) and _measured(emitters.get("catalogued")) and _measured(emitters.get("documented"))
            and _measured(emitters.get("bound")) and emitters["documented"] <= emitters["catalogued"]
            and emitters["bound"] <= emitters["catalogued"]):
        summary["emitters"] = {key: emitters[key] for key in ("catalogued", "documented", "bound")}
        for field in ("bindings", "declaredBindings"):
            if _measured(emitters.get(field)):
                summary["emitters"][field] = emitters[field]
    meta = record.get("metaEmitters")
    if (isinstance(meta, dict) and all(_measured(meta.get(field)) for field in
                                       ("descriptors", "compilerEmitters", "features", "tools"))
            and meta["compilerEmitters"] <= meta["descriptors"]):
        summary["metaEmitters"] = {field: meta[field] for field in ("descriptors", "compilerEmitters", "features", "tools")}
    ecosystem = record.get("ecosystem")
    if isinstance(ecosystem, dict) and _measured(ecosystem.get("components")):
        summary["ecosystem"] = {"components": ecosystem["components"]}
    ingestion = record.get("ingestion")
    if (isinstance(ingestion, dict) and all(_measured(ingestion.get(field)) for field in
                                            ("resources", "effects", "categories", "immutableExcludes", "excludedPaths"))):
        summary["ingestion"] = {field: ingestion[field] for field in
                                ("resources", "effects", "categories", "immutableExcludes", "excludedPaths")}
    mcps = record.get("mcps")
    if (isinstance(mcps, dict) and _measured(mcps.get("tools")) and _measured(mcps.get("events"))
            and isinstance(mcps.get("entries"), list)
            and all(isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("route"), str)
                    for row in mcps["entries"])):
        summary["mcps"] = {"tools": mcps["tools"], "events": mcps["events"],
                           "entries": [{"id": row["id"], "route": row["route"]} for row in mcps["entries"]]}
    return summary


def _polyglot_inventory(ctx: RequestContext) -> dict | None:
    directory = os.environ.get("RHEX_OPENVIKING_CONTEXT_CATALOG")
    if not directory:
        return None
    identity = [ctx.account_id, ctx.user.user_id]
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    root = Path(directory)
    path = root / key / "polyglot.json"
    try:
        if not root.is_absolute() or path.resolve() != path or path.stat().st_size > POLYGLOT_LIMIT:
            return None
        record = json.loads(path.read_bytes())
        if record.get("schema") != POLYGLOT_SCHEMA:
            return None
        observed = record.get("observedAt")
        if not isinstance(observed, str) or not datetime.fromisoformat(observed).tzinfo:
            return None
        summary = _polyglot_sections(record)
        return summary if "components" in summary else None
    except (FileNotFoundError, OSError, ValueError, KeyError, TypeError):
        return None


class ContextInventoryProvider:
    """Best-effort current-state context counter with a short TTL cache."""

    def __init__(self, service: Any, *, ttl_seconds: float = 10.0) -> None:
        self._service = service
        self._ttl_seconds = max(float(ttl_seconds), 0.0)
        self._cache: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
        self._last_success: OrderedDict[tuple, str] = OrderedDict()
        self._locks: dict[tuple, tuple[asyncio.Lock, int]] = {}

    async def get_counts(self, ctx: RequestContext) -> dict:
        """Return current context counts for the caller's tenant scope."""
        key = (ctx.account_id, ctx.user.user_id, ctx.role, tuple(sorted(ctx.group_ids)), ctx.actor_peer_id, ctx.bypass_acl)
        if ctx.data_access is not None:
            return await self._read_counts(ctx, None)
        acl = getattr(getattr(self._service, "viking_fs", None), "acl_manager", None)
        if acl is not None:
            try:
                # The native ACL can change without altering a caller's identity or groups.
                enabled = await acl.is_enabled(ctx.account_id)
            except Exception:
                enabled = True
            if enabled:
                self._cache.pop(key, None)
                return await self._read_counts(ctx, key)
        cached = self._cache.get(key)
        if cached and time.monotonic() - cached[0] < self._ttl_seconds:
            self._cache.move_to_end(key)
            return deepcopy(cached[1])

        # Serialize refreshes of one identity without blocking unrelated tenants.
        lock, users = self._locks.get(key, (asyncio.Lock(), 0))
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                cached = self._cache.get(key)
                if cached and time.monotonic() - cached[0] < self._ttl_seconds:
                    self._cache.move_to_end(key)
                    return deepcopy(cached[1])
                # ACL could have changed while this request waited for a refresh.
                if acl is not None:
                    try:
                        enabled = await acl.is_enabled(ctx.account_id)
                    except Exception:
                        enabled = True
                    if enabled:
                        self._cache.pop(key, None)
                        return await self._read_counts(ctx, key)
                counts = await self._read_counts(ctx, key)
                # A temporary outage must be retried on the next observation.
                if self._ttl_seconds > 0 and not counts.get("unavailable"):
                    self._cache[key] = (time.monotonic(), deepcopy(counts))
                    self._cache.move_to_end(key)
                    while len(self._cache) > MAX_CACHED_IDENTITIES:
                        self._cache.popitem(last=False)
                else:
                    self._cache.pop(key, None)
                return counts
        finally:
            _, users = self._locks[key]
            if users == 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)

    async def _read_counts(self, ctx: RequestContext, identity: tuple | None) -> dict:
        user_root = canonical_user_root(ctx)

        files, skills, memories, catalog, polyglot = await asyncio.gather(
            self._file_count("viking://resources", ctx=ctx),
            self._skill_count(f"{user_root}/skills", ctx=ctx),
            self._file_count(f"{user_root}/memories", ctx=ctx, memories=True),
            asyncio.to_thread(_catalog_coverage, ctx),
            asyncio.to_thread(_polyglot_inventory, ctx),
        )
        result = {"files": files, "skills": skills, "memories": memories}
        unavailable = [key for key, count in result.items() if count is None]
        if unavailable:
            result.update(total=None, unavailable=unavailable, last_success_at=self._last_success.get(identity))
        else:
            result["total"] = files + skills + memories
            if identity is not None:
                self._last_success[identity] = datetime.now(timezone.utc).isoformat()
                self._last_success.move_to_end(identity)
                while len(self._last_success) > MAX_CACHED_IDENTITIES:
                    self._last_success.popitem(last=False)
        result["scope"] = {"account": ctx.account_id, "user": ctx.user.user_id}
        if catalog is not None and identity is not None:
            result["catalog"] = catalog
        if polyglot is not None and identity is not None:
            result["polyglot"] = polyglot
        return result

    async def _skill_count(self, uri: str, *, ctx: RequestContext) -> int | None:
        fs = getattr(self._service, "fs", None)
        if fs is None:
            return None
        async def page(root, offset, limit):
            found = await fs.ls(root, ctx, offset=offset, node_limit=limit, sort_by="name",
                                include_abstract=False, include_overview=False)
            return found.entries, found.has_more
        async def read_definition(name, limit):
            resolved, body = await fs._read_content(name, ctx, max_bytes=limit)
            if resolved != name:
                raise ValueError("skill definition resolved outside its requested URI")
            return body

        return await readable_skill_count(uri, page, lambda name: fs.stat(name, ctx=ctx, skip_count=True),
                                         lambda name: fs.read_visible(name, ctx),
                                         missing=(FileNotFoundError, AGFSNotFoundError, NotFoundError),
                                         denied=(PermissionDeniedError,), read_bounded=read_definition)

    async def _file_count(self, uri: str, *, ctx: RequestContext, memories: bool = False) -> int | None:
        fs_service = getattr(self._service, "fs", None)
        if fs_service is None:
            return None
        try:
            return await file_count(fs_service, uri, ctx, memories=memories)
        except Exception as exc:
            logger.warning("Usage/Audit %s inventory unavailable (%s)",
                           "memory" if memories else "resource file", type(exc).__name__)
            return None
