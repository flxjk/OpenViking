# Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd.
# SPDX-License-Identifier: AGPL-3.0
"""Count distinct, readable native skill packages using a caller-scoped filesystem."""
import asyncio
from urllib.parse import unquote

from openviking.core.skill_loader import SkillLoader

PAGE = 128
MAX_ENTRIES = 4096
MAX_FILE_BYTES = 512 * 1024
MAX_TOTAL_BYTES = 96 * 1024 * 1024
FANOUT = 8
METHOD = "readable-package-definitions/1"


async def directory_members(root, list_page):
    seen, directories = set(), set()
    offset = 0
    while True:
        rows, more = await list_page(root, offset, PAGE)
        if not isinstance(rows, list) or type(more) is not bool or len(rows) > PAGE or more and not rows:
            raise ValueError("incomplete skill directory page")
        for item in rows:
            if not isinstance(item, dict) or type(item.get("isDir")) is not bool:
                raise ValueError("incomplete skill directory record")
            uri = item.get("uri")
            if not isinstance(uri, str) or not uri.startswith(root + "/"):
                raise ValueError("invalid skill directory scope")
            name = uri[len(root) + 1:]
            decoded = unquote(name)
            if (not name or decoded in (".", "..") or any(char in decoded for char in "/\\\0")
                    or "?" in name or uri in seen):
                raise ValueError("unstable skill directory page")
            seen.add(uri)
            if item["isDir"] and not decoded.startswith("."):
                directories.add(uri)
        offset += len(rows)
        if offset > MAX_ENTRIES:
            raise ValueError("skill directory exceeds the inventory bound")
        if not more:
            return directories


async def readable_skill_count(namespace, list_page, stat_file, read_file, *, missing, denied, read_bounded=None):
    """Return None if the scoped listing, source reads or size bounds prevent a complete observation."""
    spent = 0
    unreadable = missing + denied

    async def definition(parent):
        nonlocal spent
        uri = parent + "/SKILL.md"
        try:
            info = await stat_file(uri)
            if info.get("isDir") is True:
                return False
            size = info.get("size")
            if info.get("isDir") is not False or type(size) is not int or not 0 <= size <= MAX_FILE_BYTES:
                raise ValueError("unverified skill definition size")
            spent += size
            if spent > MAX_TOTAL_BYTES:
                raise ValueError("skill readback byte limit reached")
            text = await (read_bounded(uri, size) if read_bounded is not None else read_file(uri))
        except unreadable:
            return False
        if not isinstance(text, str) or len(text.encode()) > MAX_FILE_BYTES:
            raise ValueError("incomplete skill definition read")
        spent += max(0, len(text.encode()) - size)
        if spent > MAX_TOTAL_BYTES:
            raise ValueError("skill readback byte limit reached")
        try:
            skill = SkillLoader.parse(text)
        except ValueError:
            return False
        return (skill["name"] == parent.rsplit("/", 1)[-1] and isinstance(skill["description"], str)
                and bool(skill["description"].strip()))

    try:
        async with asyncio.timeout(60):
            try:
                roots = await directory_members(namespace, list_page)
            except missing:
                parent = namespace.rsplit("/", 1)[0]
                return 0 if namespace not in await directory_members(parent, list_page) else None
            count, ordered = 0, sorted(roots)
            for position in range(0, len(ordered), FANOUT):
                batch = ordered[position:position + FANOUT]
                async with asyncio.TaskGroup() as group:
                    jobs = [group.create_task(definition(uri)) for uri in batch]
                count += sum(job.result() for job in jobs)
            return count if roots == await directory_members(namespace, list_page) else None
    except Exception:
        return None
