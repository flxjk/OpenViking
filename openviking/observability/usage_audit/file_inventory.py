# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd.
# SPDX-License-Identifier: AGPL-3.0
"""Count native resource files and the current user's memory graph records."""
import asyncio
from collections import deque
from urllib.parse import unquote

from openviking.pyagfs.exceptions import AGFSNotFoundError
from openviking.session.memory.utils.memory_file_utils import MemoryFileUtils
from openviking.storage.acl import AclAction, AclLevel
from openviking_cli.exceptions import NotFoundError


PAGE = 256
FANOUT = 16
MAX_ROWS = 65_536
MAX_PAGES = 4_096
SCAN_TIMEOUT_SECONDS = 30
MEMORY_READ_TIMEOUT_SECONDS = 20
MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_MEMORY_BYTES = 32 * 1024 * 1024
MISSING = (FileNotFoundError, AGFSNotFoundError, NotFoundError)


async def file_count(fs, root, ctx, *, memories=False):
    """Return one bounded observation of the caller-visible native inventory."""

    async def snapshot():
        # Budget each observation independently, including its root probe.
        pages = rows_seen = 0

        async def children(parent, probe=None):
            nonlocal pages, rows_seen
            prefix = parent if parent == "viking://" else parent + "/"
            found, seen = {}, set()
            offset = 0
            while True:
                pages += 1
                if pages > MAX_PAGES:
                    raise ValueError("directory page budget exceeded")
                page = await fs.ls(parent, ctx, offset=offset, node_limit=PAGE, sort_by="name",
                                   show_all_hidden=False, include_abstract=False, include_overview=False)
                rows, more = page.entries, page.has_more
                if not isinstance(rows, list) or type(more) is not bool or len(rows) > PAGE or (more and not rows):
                    raise ValueError("incomplete directory page")
                rows_seen += len(rows)
                if rows_seen > MAX_ROWS:
                    raise ValueError("directory entry budget exceeded")
                for entry in rows:
                    if not isinstance(entry, dict):
                        raise ValueError("invalid native directory record")
                    uri = entry.get("uri")
                    if not isinstance(uri, str) or not uri.startswith(prefix) or uri in seen:
                        raise ValueError("invalid or repeated directory entry")
                    name = uri[len(prefix):]
                    decoded = unquote(name)
                    # VikingURI treats '#' as a literal storage filename character.
                    # Reject actual traversal, query strings and encoded separators.
                    if (not name or decoded in (".", "..") or
                            any(ch in decoded for ch in "/\\\0") or "?" in name):
                        raise ValueError("directory entry is not a direct child")
                    seen.add(uri)
                    if decoded.startswith("."):
                        continue
                    directory, access = entry.get("isDir"), entry.get("access")
                    if type(directory) is not bool:
                        raise ValueError("missing native file type")
                    if access == "denied":
                        if uri == probe:
                            raise PermissionError("inventory root cannot be read")
                        continue
                    if access == "container":
                        if not directory:
                            raise ValueError("file is only traversable")
                    elif not AclLevel(access).allows(AclAction.READ):
                        continue
                    if directory:
                        found[uri] = (True, None)
                    elif not memories or name.endswith(".md"):
                        found[uri] = (False, entry.get("size") if memories else None)
                if not more:
                    return found
                offset += len(rows)

        try:
            starting = await children(root)
        except MISSING:
            parent = root.rsplit("/", 1)[0] if "/" in root.removeprefix("viking://") else "viking://"
            if root in await children(parent, probe=root):
                raise ValueError("listed inventory root is unavailable")
            return {}
        pending, files = deque(), {}

        def append(items):
            for uri, (directory, size) in items.items():
                if directory:
                    pending.append(uri)
                else:
                    files[uri] = size

        append(starting)
        while pending:
            batch = [pending.popleft() for _ in range(min(FANOUT, len(pending)))]
            async with asyncio.TaskGroup() as group:
                work = [group.create_task(children(uri)) for uri in batch]
            for job in work:
                append(job.result())
        return files

    async def bounded_snapshot():
        async with asyncio.timeout(SCAN_TIMEOUT_SECONDS):
            return await snapshot()

    files = await bounded_snapshot()
    count = len(files)
    if memories:
        # Match MemoryGraphView's nonempty, non-sidecar Markdown records.
        # Reserve the byte budget before scheduling any bounded native reads.
        remaining = MAX_MEMORY_BYTES
        for size in files.values():
            if type(size) is not int or not 0 <= size <= min(MAX_DOCUMENT_BYTES, remaining):
                raise ValueError("memory record exceeds the read budget")
            remaining -= size

        async def read_memory(uri, size):
            resolved, body = await fs._read_content(uri, ctx, max_bytes=size)
            if resolved != uri or not isinstance(body, str):
                raise ValueError("incomplete native memory readback")
            if not body:
                return False
            MemoryFileUtils.read(body, uri=uri)
            return True

        count, items = 0, list(files.items())
        async with asyncio.timeout(MEMORY_READ_TIMEOUT_SECONDS):
            for position in range(0, len(items), FANOUT):
                async with asyncio.TaskGroup() as group:
                    work = [group.create_task(read_memory(uri, size))
                            for uri, size in items[position:position + FANOUT]]
                count += sum(job.result() for job in work)
    if files != await bounded_snapshot():
        raise ValueError("inventory changed during observation")
    return count
