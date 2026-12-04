# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd.
# SPDX-License-Identifier: AGPL-3.0

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from openviking.observability.usage_audit.inventory import ContextInventoryProvider
from openviking.pyagfs.exceptions import AGFSNotFoundError
from openviking.server.identity import RequestContext, Role
from openviking_cli.session.user_id import UserIdentifier


def _ctx() -> RequestContext:
    return RequestContext(
        user=UserIdentifier(account_id="acct-1", user_id="user-1"),
        role=Role.USER,
    )


class FakeFSService:
    def __init__(self) -> None:
        self.calls = []
        self.listings = []
        self.reads = []
        self.names = ["one", "two", "three"]
        self.skills = "viking://user/user-1/skills"
        self.memory = "viking://user/user-1/memories"
        self.resources = "viking://resources"
        self.contents = {f"{self.memory}/preferences/{i}.md": b"Reviewed preference" for i in range(5)}
        self.contents.update({f"{self.resources}/folder/report.pdf": b"document", f"{self.resources}/empty": b"",
                              f"{self.resources}/.history/old.pdf": b"archived", f"{self.resources}/locked.txt": b"private",
                              f"{self.memory}/references.json": b"[]", f"{self.memory}/empty.md": b"",
                              f"{self.memory}/.overview.md": b"index", f"{self.memory}/private.md": b"private"})
        self.denied = {f"{self.resources}/locked.txt", f"{self.memory}/private.md"}
        self.memory_reads = []

    def definition(self, name):
        return f"---\nname: {name}\ndescription: Check {name}\n---\nRun the check."

    async def stat(self, uri, *, ctx, skip_count=False):
        self.calls.append((uri, ctx))
        if uri.endswith("/SKILL.md"):
            name = uri.split("/")[-2]
            if name in self.names:
                return {"isDir": False, "size": len(self.definition(name).encode())}
            raise FileNotFoundError(uri)
        return {
            "viking://resources": {"count": 2},
            self.skills: {"count": 3},
            "viking://user/user-1/memories": {"count": 5},
        }[uri]

    async def ls(self, uri, ctx, *, offset, node_limit, **kwargs):
        self.listings.append((offset, ctx))
        if uri == self.skills:
            rows = [{"uri": f"{uri}/{name}", "isDir": name != "notes.txt"}
                    for name in sorted([*self.names, ".history", "notes.txt", "folder"])]
        else:
            keys = {uri + "/" + key[len(uri) + 1:].split("/", 1)[0] for key in self.contents if key.startswith(uri + "/")}
            rows = [{"uri": key, "isDir": key not in self.contents, "size": len(self.contents.get(key, b"")),
                     "access": "denied" if key in self.denied else "read"} for key in sorted(keys)]
        return SimpleNamespace(entries=rows[offset:offset + node_limit], has_more=len(rows) > offset + node_limit)

    async def read_visible(self, uri, ctx):
        self.reads.append((uri, ctx))
        return self.definition(uri.split("/")[-2])

    async def _read_content(self, uri, ctx, *, max_bytes):
        assert uri not in self.denied
        if uri.endswith("/SKILL.md"):
            body = await self.read_visible(uri, ctx)
            assert len(body.encode()) <= max_bytes
            return uri, body
        self.memory_reads.append((uri, ctx))
        value = self.contents[uri]
        assert len(value) <= max_bytes
        return uri, value.decode()


class FailingFSService:
    async def stat(self, uri, *, ctx):
        raise RuntimeError(f"stat unavailable for {uri}")


class MissingFSService:
    async def stat(self, uri, *, ctx):
        raise AGFSNotFoundError(uri)

    async def ls(self, uri, ctx, **kwargs):
        if uri in ("viking://user/user-1", "viking://"):
            return SimpleNamespace(entries=[], has_more=False)
        raise AGFSNotFoundError(uri)


@pytest.mark.asyncio
async def test_context_inventory_counts_readable_skill_packages_in_the_callers_scope():
    fs = FakeFSService()
    provider = ContextInventoryProvider(
        SimpleNamespace(fs=fs),
        ttl_seconds=0,
    )
    ctx = _ctx()

    counts = await provider.get_counts(ctx)

    assert counts == {"files": 2, "skills": 3, "memories": 5, "total": 10, "scope": {"account": "acct-1", "user": "user-1"}}
    assert all(call_ctx is ctx for _, call_ctx in [*fs.calls, *fs.listings, *fs.reads, *fs.memory_reads])
    assert fs.skills not in {uri for uri, _ in fs.calls}
    assert {uri for uri, _ in fs.reads} == {f"{fs.skills}/{name}/SKILL.md" for name in fs.names}


@pytest.mark.asyncio
async def test_files_and_memory_graph_records_change_without_vector_index_updates():
    fs, ctx = FakeFSService(), _ctx()
    provider = ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0)
    before = await provider.get_counts(ctx)
    fs.contents[f"{fs.resources}/folder/new.bin"] = b"\x00\x01"
    fs.contents[f"{fs.memory}/events/new.md"] = b"Stored event\n\n<!-- MEMORY_FIELDS\n{\"version\": 2}\n-->"
    after = await provider.get_counts(ctx)
    assert (before["files"], before["memories"], after["files"], after["memories"]) == (2, 5, 3, 6)
    assert (await fs.stat(fs.resources, ctx=ctx))["count"] == 2
    assert (await fs.stat(fs.memory, ctx=ctx))["count"] == 5
    assert not any(uri in fs.denied or "/." in uri or uri.endswith(".json") for uri, _ in fs.memory_reads)


@pytest.mark.asyncio
async def test_incomplete_resource_page_and_unreadable_memory_do_not_return_partial_totals():
    fs, ctx = FakeFSService(), _ctx()
    for i in range(260):
        fs.contents[f"{fs.resources}/{i:03d}.txt"] = b"x"
    provider = ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0)
    assert (await provider.get_counts(ctx))["files"] == 262
    original = fs.ls

    async def partial(uri, ctx, **kwargs):
        if uri == fs.resources and kwargs["offset"]:
            raise OSError("listing unavailable")
        return await original(uri, ctx, **kwargs)

    async def unreadable(uri, ctx, *, max_bytes):
        if uri.endswith("/SKILL.md"):
            return uri, fs.definition(uri.split("/")[-2])
        raise OSError("memory file unavailable")

    fs.ls, fs._read_content = partial, unreadable
    counts = await provider.get_counts(ctx)
    assert counts["unavailable"] == ["files", "memories"]
    assert counts["files"] is counts["memories"] is counts["total"] is None


@pytest.mark.asyncio
async def test_dashboard_rechecks_mutable_native_acl_within_the_usage_cache_ttl():
    fs, ctx = FakeFSService(), _ctx()

    class EnabledACL:
        async def is_enabled(self, account):
            return True

    service = SimpleNamespace(fs=fs, viking_fs=SimpleNamespace(acl_manager=EnabledACL()))
    provider = ContextInventoryProvider(service, ttl_seconds=60)
    assert (await provider.get_counts(ctx))["files"] == 2
    fs.denied.add(f"{fs.resources}/folder")
    assert (await provider.get_counts(ctx))["files"] == 1


@pytest.mark.asyncio
async def test_new_package_increases_skills_with_unchanged_directory_vector_stat():
    fs, ctx = FakeFSService(), _ctx()
    provider = ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0)
    assert (await provider.get_counts(ctx))["skills"] == 3
    before = await fs.stat(fs.skills, ctx=ctx)
    fs.names.append("four")
    after = await provider.get_counts(ctx)
    assert (after["skills"], after["total"]) == (4, 11)
    assert await fs.stat(fs.skills, ctx=ctx) == before == {"count": 3}


@pytest.mark.asyncio
async def test_skill_pages_are_complete_and_an_unavailable_continuation_is_unknown():
    fs, ctx = FakeFSService(), _ctx()
    fs.names = [f"skill-{index:03d}" for index in range(130)]
    provider = ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0)
    assert (await provider.get_counts(ctx))["skills"] == 130
    assert any(offset == 128 for offset, _ in fs.listings)
    original = fs.ls

    async def fails_on_continuation(uri, ctx, **kwargs):
        if kwargs["offset"]:
            raise OSError("next page unavailable")
        return await original(uri, ctx, **kwargs)

    fs.ls = fails_on_continuation
    counts = await provider.get_counts(ctx)
    assert counts["skills"] is None and counts["total"] is None and counts["unavailable"] == ["skills"]


@pytest.mark.asyncio
async def test_hidden_invalid_or_invisible_definitions_are_excluded():
    from openviking_cli.exceptions import PermissionDeniedError

    class VisibilityFS(FakeFSService):
        async def read_visible(self, uri, ctx):
            name = uri.split("/")[-2]
            if name == "one":
                raise PermissionDeniedError("not readable", resource=uri)
            if name == "two":
                return "invalid"
            return await super().read_visible(uri, ctx)

    provider = ContextInventoryProvider(SimpleNamespace(fs=VisibilityFS()), ttl_seconds=0)
    assert (await provider.get_counts(_ctx()))["skills"] == 1


@pytest.mark.asyncio
async def test_context_inventory_treats_missing_roots_as_empty():
    provider = ContextInventoryProvider(
        SimpleNamespace(fs=MissingFSService()),
        ttl_seconds=0,
    )

    with patch("openviking.observability.usage_audit.inventory.logger.warning") as warning:
        counts = await provider.get_counts(_ctx())

    assert counts == {"files": 0, "skills": 0, "memories": 0, "total": 0, "scope": {"account": "acct-1", "user": "user-1"}}
    warning.assert_not_called()


@pytest.mark.asyncio
async def test_context_inventory_warns_on_unexpected_listing_failures():
    provider = ContextInventoryProvider(
        SimpleNamespace(fs=FailingFSService()),
        ttl_seconds=0,
    )

    with patch("openviking.observability.usage_audit.inventory.logger.warning") as warning:
        counts = await provider.get_counts(_ctx())

    assert counts == {"files": None, "skills": None, "memories": None, "total": None, "scope": {"account": "acct-1", "user": "user-1"},
                      "unavailable": ["files", "skills", "memories"], "last_success_at": None}
    warning.assert_called()


@pytest.mark.asyncio
async def test_partial_outage_keeps_real_zero_and_last_success():
    service = SimpleNamespace(fs=FakeFSService())
    provider = ContextInventoryProvider(service, ttl_seconds=0)
    ctx = _ctx()
    assert (await provider.get_counts(ctx))["total"] == 10

    class PartialFS:
        async def stat(self, uri, *, ctx):
            if uri == "viking://resources":
                raise OSError("inventory unavailable")
            return {"count": 0}

        async def ls(self, uri, ctx, **kwargs):
            if uri == "viking://resources":
                raise OSError("inventory unavailable")
            return SimpleNamespace(entries=[], has_more=False)

    service.fs = PartialFS()
    counts = await provider.get_counts(ctx)
    assert counts["unavailable"] == ["files"] and counts["total"] is None
    assert counts["files"] is None and counts["skills"] == counts["memories"] == 0
    assert counts["last_success_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["report#2.pdf", "percent%25.md", "space name.txt", "данные.txt"])
async def test_native_literal_filenames_do_not_disable_inventory(filename):
    fs = FakeFSService()
    fs.contents[f"{fs.resources}/folder/{filename}"] = b"x"
    counts = await ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0).get_counts(_ctx())
    assert counts["files"] == 3
    assert counts["total"] == 11


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["%2fescape", "%5cescape", "%00", "..", "%2e%2e", "query?value"])
async def test_unsafe_listing_never_publishes_partial_count(name):
    fs = FakeFSService()
    fs.contents[f"{fs.resources}/{name}"] = b"x"
    counts = await ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0).get_counts(_ctx())
    assert counts["files"] is None
    assert counts["total"] is None
    assert counts["skills"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 1, 255, 256, 257, 512, 996])
async def test_file_inventory_page_boundaries(size):
    from openviking.observability.usage_audit.file_inventory import file_count
    fs = FakeFSService()
    fs.contents = {f"{fs.resources}/{i:04d}.bin": b"x" for i in range(size)}
    assert await file_count(fs, fs.resources, _ctx()) == size
    assert len(fs.listings) == 2 * max(1, (size + 255) // 256)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [0, 1, 125, 126, 128, 414, 1024])
async def test_skill_inventory_page_boundaries(size):
    fs = FakeFSService()
    fs.names = [f"skill-{i:04d}" for i in range(size)]
    counts = await ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0).get_counts(_ctx())
    assert counts["skills"] == size
    assert len(fs.reads) == size


@pytest.mark.asyncio
async def test_inventory_recovers_immediately_after_failed_observation():
    service = SimpleNamespace(fs=FailingFSService())
    provider = ContextInventoryProvider(service, ttl_seconds=60)
    assert (await provider.get_counts(_ctx()))["total"] is None
    service.fs = FakeFSService()
    assert (await provider.get_counts(_ctx()))["total"] == 10


@pytest.mark.asyncio
async def test_cache_returns_independent_nested_results():
    provider = ContextInventoryProvider(SimpleNamespace(fs=FakeFSService()), ttl_seconds=60)
    first = await provider.get_counts(_ctx())
    first["scope"]["user"] = "mutated"
    first["files"] = 9999
    second = await provider.get_counts(_ctx())
    second["scope"]["account"] = "mutated"
    assert (await provider.get_counts(_ctx())) == {
        "files": 2, "skills": 3, "memories": 5, "total": 10,
        "scope": {"account": "acct-1", "user": "user-1"},
    }


@pytest.mark.asyncio
async def test_concurrent_same_identity_shares_complete_observation():
    fs = FakeFSService()
    provider = ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=60)
    first, second = await asyncio.gather(provider.get_counts(_ctx()), provider.get_counts(_ctx()))
    assert first == second
    assert len(fs.reads) == 3
    assert provider._locks == {}


@pytest.mark.asyncio
async def test_concurrent_other_account_is_not_blocked_by_first_account():
    started, release = asyncio.Event(), asyncio.Event()
    provider = ContextInventoryProvider(SimpleNamespace(fs=FakeFSService()), ttl_seconds=60)
    original = provider._read_counts

    async def delayed(ctx, identity):
        if ctx.account_id == "acct-1":
            started.set()
            await release.wait()
        return await original(ctx, identity)

    provider._read_counts = delayed
    task = asyncio.create_task(provider.get_counts(_ctx()))
    try:
        await started.wait()
        other = RequestContext(user=UserIdentifier("acct-2", "user-1"), role=Role.USER)
        result = await asyncio.wait_for(provider.get_counts(other), timeout=1)
        assert result["scope"]["account"] == "acct-2"
        assert not task.done()
    finally:
        release.set()
        await task
    assert provider._locks == {}


@pytest.mark.asyncio
async def test_memory_read_budget_is_reserved_before_reading(monkeypatch):
    from openviking.observability.usage_audit import file_inventory
    fs = FakeFSService()
    monkeypatch.setattr(file_inventory, "MAX_MEMORY_BYTES", 1)
    counts = await ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0).get_counts(_ctx())
    assert counts["memories"] is None
    assert counts["files"] == 2
    assert not fs.memory_reads


@pytest.mark.asyncio
async def test_resource_mutation_between_observations_is_not_a_valid_total():
    fs = FakeFSService()
    original = fs.ls
    observations = 0

    async def changing(uri, ctx, **kwargs):
        nonlocal observations
        if uri == fs.resources and kwargs["offset"] == 0:
            observations += 1
            if observations == 2:
                fs.contents[f"{uri}/new.pdf"] = b"x"
        return await original(uri, ctx, **kwargs)

    fs.ls = changing
    counts = await ContextInventoryProvider(SimpleNamespace(fs=fs), ttl_seconds=0).get_counts(_ctx())
    assert counts["files"] is None
    assert counts["total"] is None
