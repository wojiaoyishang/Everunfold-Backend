"""Reconcile a pinned repository tree with plugin-owned drafts in the worker transaction."""

import asyncio
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import NAMESPACE_URL, uuid4, uuid5

import httpx2 as httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.permissions import Actor
from app.modules.auth.service import AuthFailure
from app.modules.content.collaboration.document import decode, project, references
from app.modules.content.collaboration.epochs import replace_epoch
from app.modules.content.collaboration.models import CollaborationDocument
from app.modules.content.draft_models import ContentDraft, DraftRevision
from app.modules.content.draft_schemas import DraftBlock, DraftCreate, DraftFields, DraftSave
from app.modules.content.draft_service import DraftService
from app.modules.content.merge_lock import active_merge
from app.modules.content.version_service import snapshot_fields
from app.modules.media.locking import lock_references
from app.modules.media.media_validation import validate_media
from app.modules.media.schemas import MediaUpload
from app.modules.media.service import MediaService
from app.modules.media.upload_schemas import MIB

from .bindings import GitBlogSyncBinding
from .config import SyncSource
from .markdown import parse_markdown
from .patterns import matches_markdown
from .transport import Blob, RepositoryReader, Snapshot, SyncError

MAX_MATCHES = 256
MAX_MARKDOWN_CHARS = 100_000  # One native Markdown block retains list and code fence boundaries.


@dataclass(frozen=True)
class SyncResult:
    commit: str
    created: int
    updated: int
    unchanged: int
    conflicts: tuple[str, ...]


@dataclass(frozen=True)
class Change:
    path: str
    title: str
    body: str
    digest: str
    image_paths: tuple[str, ...]


def source_key(source: SyncSource, path: str) -> tuple[str, str, str, str]:
    return (source.provider, source.repository, source.branch, path)


async def import_image(
    reader: RepositoryReader, media: MediaService, actor: Actor, path: str, blob: Blob
) -> str:
    if not actor.has("media:upload"):
        raise SyncError("规则所有者没有向媒体库上传图片的权限")
    name = PurePosixPath(path).name
    if len(name) > 160:
        raise SyncError("仓库图片文件名超过媒体库限制")
    limits = await media.upload_limits()
    data = await reader.read_blob(blob, max(limits.image_mb, limits.svg_mb) * MIB)
    # Check the actual format before a library upload could accept arbitrary bytes as a file.
    mime, ext = await asyncio.to_thread(validate_media, data, limits)
    if not mime.startswith("image/"):
        raise SyncError("Markdown 图片引用指向了非图片文件")
    # A misleading extension must not dispatch the native workflow as a font or an attachment.
    extensions = {ext, "jpeg"} if ext == "jpg" else {ext}
    if PurePosixPath(name).suffix.lower().lstrip(".") not in extensions:
        name = f"{PurePosixPath(name).stem[:148]}.{ext}"
    # Worker retries must observe the existing receipt when a mirror is still processing.
    # A fresh enqueue gets another generation and can retry a compensated upload.
    request_id = uuid5(reader.source.id, json.dumps([reader.source.generation, name, blob.sha]))
    upload = MediaUpload(filename=name, upload_id=str(request_id))
    item = await media.upload_media(upload, data, actor.id)
    return "site://media/" + item.id.removeprefix("media:")


def input_digest(tree: Snapshot, blob: Blob, images: Sequence[str]) -> str:
    inputs = [blob.sha]
    for path in images:
        image = tree.files.get(path)
        if image is None:
            raise SyncError(f"Markdown 引用的仓库图片不存在：{path[:180]}")
        inputs.append(image.sha)
    return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()


async def stage_files(
    session: AsyncSession,
    settings: Settings,
    source: SyncSource,
    actor: Actor,
    reader: RepositoryReader,
    tree: Snapshot,
) -> tuple[list[Change], int]:
    paths = sorted(path for path in tree.files if matches_markdown(path, source.paths))
    if len(paths) > MAX_MATCHES:
        raise SyncError(f"匹配文件超过 {MAX_MATCHES} 个，请收窄路径规则")
    bindings = {
        binding.path: binding
        for binding in await session.scalars(
            select(GitBlogSyncBinding).where(
                GitBlogSyncBinding.provider == source.provider,
                GitBlogSyncBinding.repository == source.repository,
                GitBlogSyncBinding.branch == source.branch,
                GitBlogSyncBinding.path.in_(paths),
            )
        )
    }
    staged: list[Change] = []
    imported: dict[str, str] = {}
    # MediaService manages its own commits and plugin upload steps. Finish media I/O before
    # taking the draft writer lock, and keep those commits outside the rule/draft transaction.
    async with AsyncSession(bind=session.bind, expire_on_commit=False) as media_session:
        media = MediaService(media_session, settings)
        for path in paths:
            blob = tree.files[path]
            binding = bindings.get(path)
            if (
                binding is not None
                and binding.image_paths is not None
                and all(image in tree.files for image in binding.image_paths)
                and binding.digest == input_digest(tree, blob, binding.image_paths)
            ):
                continue
            data = await reader.read_blob(blob, MAX_MARKDOWN_CHARS * 4 + 3)
            try:
                body = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise SyncError("Markdown 文件必须使用 UTF-8 编码") from None
            if len(body) > MAX_MARKDOWN_CHARS:
                raise SyncError("Markdown 文件超过单个正文区块的 100000 字符限制")
            try:
                document = parse_markdown(body, path)
            except ValueError as exc:
                raise SyncError(f"Markdown 图片路径无效：{path}") from exc
            images = document.images
            digest = input_digest(tree, blob, images)
            if binding is not None and binding.digest == digest:
                # First sync after upgrading an existing draft records its dependencies.
                binding.image_paths = list(images)
                continue
            urls: dict[str, str] = {}
            for image in document.images:
                image_blob = tree.files[image]
                if image_blob.sha not in imported:
                    imported[image_blob.sha] = await import_image(
                        reader, media, actor, image, image_blob
                    )
                urls[image] = imported[image_blob.sha]
            rendered = document.render(urls)
            if len(rendered) > MAX_MARKDOWN_CHARS:
                raise SyncError("替换图片后的 Markdown 超过单个正文区块的 100000 字符限制")
            staged.append(Change(path, document.title, rendered, digest, images))
    return staged, len(paths) - len(staged)


async def apply_change(
    session: AsyncSession, settings: Settings, source: SyncSource, actor: Actor, change: Change
) -> str:
    key = source_key(source, change.path)
    service = DraftService(session, settings)
    binding = await session.get(GitBlogSyncBinding, key)
    block = DraftBlock(id=uuid5(NAMESPACE_URL, json.dumps(key)), content=change.body)
    fields = DraftFields(title=change.title, body=[block])
    note = "Git 仓库同步"
    if binding is None:
        result = await service.mutate(
            "create",
            DraftCreate(type_id="article", fields=fields, operation_id=uuid4()),
            actor,
            note=note,
            commit=False,
        )
        session.add(
            GitBlogSyncBinding(
                provider=source.provider,
                repository=source.repository,
                branch=source.branch,
                path=change.path,
                draft_id=result.id,
                revision=result.revision,
                digest=change.digest,
                image_paths=list(change.image_paths),
            )
        )
        return "created"

    row = await session.get(ContentDraft, binding.draft_id, with_for_update=True)
    if (
        row is None
        or not actor.allows("content:write", row.created_by)
        or row.deleted_at is not None
        or row.scheduled_for is not None
        or row.edit_mode != "blocks"
        or await active_merge(session, binding.draft_id)
    ):
        return "conflict"
    original = await session.get(DraftRevision, (row.id, binding.revision))
    if (
        not original
        or row.body != original.snapshot["body"]
        or row.title != original.snapshot["title"]
    ):
        return "conflict"
    # Publishing or editing unrelated metadata between syncs does not forfeit ownership.
    current = snapshot_fields(row)
    head = await session.get(CollaborationDocument, row.id, with_for_update=True)
    if head and project(decode(head.state), current.settings) != current:
        return "conflict"
    fields = current.model_copy(update={"title": change.title, "body": [block]})
    cutoff = None
    if head:
        await replace_epoch(session, head, fields)
        head.media_ids = sorted(set(head.media_ids) | references(fields))
        cutoff = (head.epoch, head.committed_seq)
    result = await service.mutate(
        "save",
        DraftSave(id=row.id, fields=fields, expected_revision=row.revision, operation_id=uuid4()),
        actor,
        note=note,
        collaboration_cutoff=cutoff,
        commit=False,
    )
    if head:
        head.updated_at = result.updated_at
    binding.revision, binding.digest = result.revision, change.digest
    binding.image_paths = list(change.image_paths)
    return "updated"


async def synchronize(
    session: AsyncSession, settings: Settings, source: SyncSource, actor: Actor
) -> SyncResult:
    if not actor.has("content:write"):
        raise SyncError("规则所有者没有编辑文章的权限")
    async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
        reader = RepositoryReader(client, source)
        tree = await reader.snapshot()
        try:
            changes, unchanged = await stage_files(session, settings, source, actor, reader, tree)
        except AuthFailure as exc:
            raise SyncError(f"图片未通过媒体库上传流程（错误码 {exc.code}）") from None
    created = updated = 0
    conflicts = []
    if changes:
        await lock_references(session)
    for change in changes:
        outcome = await apply_change(session, settings, source, actor, change)
        if outcome == "created":
            created += 1
        elif outcome == "updated":
            updated += 1
        else:
            conflicts.append(change.path)
    return SyncResult(tree.commit, created, updated, unchanged, tuple(conflicts))
