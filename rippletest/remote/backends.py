import os
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol
from urllib.parse import urlparse

from rippletest.io import write_bytes_file
from rippletest.remote.constants import HTTP_PREFIX, MAP_SEGMENT, MAX_MAP_BYTES


class RemoteStore(Protocol):
    def write(self, name: str, payload: bytes) -> None: ...

    def read(self, name: str) -> bytes | None: ...

    def describe(self, name: str) -> str: ...


# 目录型远端:write 使用同目录临时文件+fsync+原子替换;read 先检查大小
# 再读取,防止加载超过 MAX_MAP_BYTES 的损坏/恶意 map。
class DirectoryStore:
    def __init__(self, location: str) -> None:
        self._root = location

    def write(self, name: str, payload: bytes) -> None:
        write_bytes_file(
            os.path.join(self._root, name), payload,
            prefix=".ripple-tmp-", fsync=True)

    def read(self, name: str) -> bytes | None:
        path = os.path.join(self._root, name)
        if not os.path.isfile(path):
            return None
        if os.path.getsize(path) > MAX_MAP_BYTES:
            raise RuntimeError("remote map exceeds size limit")
        with open(path, "rb") as handle:
            return handle.read()

    def describe(self, name: str) -> str:
        return os.path.join(self._root, name)


# HTTP 远端用 PUT/GET /maps/<name> 读写;404 视为不存在,
# 读取时最多读 MAX_MAP_BYTES+1 字节并拒绝超限响应。
class HTTPStore:
    _TIMEOUT = 30

    def __init__(self, location: str) -> None:
        self._base = location.rstrip("/")

    def _endpoint(self, name: str) -> str:
        return f"{self._base}{HTTP_PREFIX}{name}"

    def write(self, name: str, payload: bytes) -> None:
        request = urllib.request.Request(
            self._endpoint(name), data=payload, method="PUT")
        with urllib.request.urlopen(request, timeout=self._TIMEOUT):
            return

    def read(self, name: str) -> bytes | None:
        try:
            with urllib.request.urlopen(
                    self._endpoint(name), timeout=self._TIMEOUT) as response:
                payload = response.read(MAX_MAP_BYTES + 1)
                if len(payload) > MAX_MAP_BYTES:
                    raise RuntimeError("remote map exceeds size limit")
                return payload
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise

    def describe(self, name: str) -> str:
        return self._endpoint(name)


# S3/GCS 共享 bucket/prefix 解析与对象 key 拼接;cloud client 惰性创建
# 并复用,describe 返回对应 scheme 的对象 URI。
class _BucketStore:
    scheme = ""

    def __init__(self, location: str, client_factory: Callable[[], Any]) -> None:
        parsed = urlparse(location)
        self._bucket = parsed.netloc
        self._prefix = parsed.path.strip("/")
        self._factory = client_factory
        self._client_instance = None

    def _client(self):
        if self._client_instance is None:
            self._client_instance = self._factory()
        return self._client_instance

    def _object_key(self, name: str) -> str:
        chunks = [MAP_SEGMENT, name]
        if self._prefix:
            chunks.insert(0, self._prefix)
        return "/".join(chunks)

    def describe(self, name: str) -> str:
        return f"{self.scheme}://{self._bucket}/{self._object_key(name)}"


class S3Store(_BucketStore):
    scheme = "s3"

    def __init__(self, location: str, client_factory: Callable[[], Any]) -> None:
        super().__init__(location, client_factory)

    def write(self, name: str, payload: bytes) -> None:
        self._client().put_object(
            Bucket=self._bucket,
            Key=self._object_key(name),
            Body=payload,
        )

    def read(self, name: str) -> bytes | None:
        client = self._client()
        try:
            response = client.get_object(
                Bucket=self._bucket, Key=self._object_key(name))
        except client.exceptions.NoSuchKey:
            return None
        stream = response["Body"]
        try:
            return stream.read()
        finally:
            closer = getattr(stream, "close", None)
            if callable(closer):
                closer()

# missing_factory 延迟导入 GCS 的 NotFound 异常类型,保持 google-cloud 依赖
# 可选;读取缺失对象时映射为 None。
class GCSStore(_BucketStore):
    scheme = "gs"

    def __init__(self, location: str, client_factory: Callable[[], Any],
                 missing_factory: Callable[[], type[BaseException]]) -> None:
        super().__init__(location, client_factory)
        self._missing_factory = missing_factory

    def _blob(self, name: str):
        return self._client().bucket(self._bucket).blob(
            self._object_key(name))

    def write(self, name: str, payload: bytes) -> None:
        self._blob(name).upload_from_string(payload)

    def read(self, name: str) -> bytes | None:
        try:
            return self._blob(name).download_as_bytes()
        except self._missing_factory():
            return None

def open_store(
    location: str,
    *,
    s3_client: Callable[[], Any],
    gcs_client: Callable[[], Any],
    gcs_not_found: Callable[[], type[BaseException]],
) -> RemoteStore:
    if location.startswith(("http://", "https://")):
        return HTTPStore(location)
    if location.startswith("s3://"):
        return S3Store(location, s3_client)
    if location.startswith("gs://"):
        return GCSStore(location, gcs_client, gcs_not_found)
    return DirectoryStore(location)
