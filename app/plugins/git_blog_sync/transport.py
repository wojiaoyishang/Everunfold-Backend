"""Read only official Git provider APIs, pinning files and images to one Git tree."""

import base64
import binascii
import json
import re
from dataclasses import dataclass
from urllib.parse import quote

import httpx2 as httpx

from .config import SyncSource

OBJECT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
TREE_BUDGET = 16 * 1024 * 1024
TRANSFER_BUDGET = 64 * 1024 * 1024
PROVIDERS = {"github": "https://api.github.com", "gitee": "https://gitee.com/api/v5"}


class SyncError(ValueError):
    """A diagnostic safe to retain in the rule's last-run status."""


@dataclass(frozen=True)
class Blob:
    sha: str
    size: int | None


@dataclass(frozen=True)
class Snapshot:
    commit: str
    files: dict[str, Blob]


def _sha(value: object) -> str:
    if not isinstance(value, str) or not OBJECT_ID.fullmatch(value):
        raise SyncError("仓库返回了无效的 Git 对象标识")
    return value


class RepositoryReader:
    def __init__(self, client: httpx.AsyncClient, source: SyncSource) -> None:
        self.client = client
        self.source = source
        self.root = f"{PROVIDERS[source.provider]}/repos/{quote(source.repository, safe='/')}"
        self.headers = {"Accept": "application/json", "User-Agent": "Everunfold-Git-Blog-Sync"}
        if source.access_token:
            scheme = "Bearer" if source.provider == "github" else "token"
            self.headers["Authorization"] = f"{scheme} {source.access_token}"
        self.remaining = TRANSFER_BUDGET

    async def _json(self, path: str, limit: int) -> dict[str, object]:
        try:
            async with self.client.stream(
                "GET", self.root + path, headers=self.headers, follow_redirects=False
            ) as response:
                if response.status_code != 200:
                    raise SyncError(
                        f"读取{self.source.provider}仓库失败（HTTP {response.status_code}）"
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    self.remaining -= len(chunk)
                    if self.remaining < 0 or len(body) + len(chunk) > limit:
                        raise SyncError("仓库响应超出同步大小限制")
                    body.extend(chunk)
            result = json.loads(body)
        except (httpx.HTTPError, OSError, UnicodeError, json.JSONDecodeError):
            raise SyncError("仓库连接失败或返回了无效的响应") from None
        if not isinstance(result, dict):
            raise SyncError("仓库返回了无效的响应")
        return result

    async def snapshot(self) -> Snapshot:
        branch = await self._json("/branches/" + quote(self.source.branch, safe=""), 256 * 1024)
        commit_info = branch.get("commit")
        if not isinstance(commit_info, dict) or branch.get("name") != self.source.branch:
            raise SyncError("仓库未返回配置分支")
        commit = _sha(commit_info.get("sha"))
        tree_id = commit  # Gitee also accepts a commit SHA when the branch omits tree metadata.
        detail = commit_info.get("commit")
        if isinstance(detail, dict) and isinstance(detail.get("tree"), dict):
            tree_id = _sha(detail["tree"].get("sha"))
        tree = await self._json(f"/git/trees/{tree_id}?recursive=1", TREE_BUDGET)
        entries = tree.get("tree")
        if tree.get("truncated") or not isinstance(entries, list):
            raise SyncError("无法获取完整仓库目录，请使用较小的文档仓库")
        files: dict[str, Blob] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                raise SyncError("仓库目录数据不完整")
            if entry.get("type") != "blob" or str(entry.get("mode")) not in {"100644", "100755"}:
                continue
            path = entry.get("path")
            if not isinstance(path, str) or len(path) > 1024 or path.count("/") > 100:
                continue
            size = entry.get("size")
            files[path] = Blob(_sha(entry.get("sha")), size if isinstance(size, int) else None)
        return Snapshot(commit, files)

    async def read_blob(self, blob: Blob, limit: int) -> bytes:
        if blob.size is not None and blob.size > limit:
            raise SyncError("仓库文件超出同步大小限制")
        # Both providers expose immutable, Base64-encoded blobs by object ID.
        record = await self._json(f"/git/blobs/{blob.sha}", limit * 3 // 2 + 8192)
        content = record.get("content")
        if (
            record.get("encoding") != "base64"
            or record.get("sha") != blob.sha
            or not isinstance(content, str)
        ):
            raise SyncError("仓库未返回指定文件的内容")
        try:
            data = base64.b64decode("".join(content.splitlines()), validate=True)
        except (binascii.Error, UnicodeError, ValueError):
            raise SyncError("仓库文件的编码无效") from None
        if len(data) > limit or (blob.size is not None and len(data) != blob.size):
            raise SyncError("仓库文件大小与目录不符或超出限制")
        return data
