import threading
from http.server import ThreadingHTTPServer

import pytest

from rippletest.remote import map_store, server


# 目录后端按 ref 存储 map;push 后能按 ref 拉取到原样内容。
def test_remote_push_pull_by_ref(tmp_path):
    local = tmp_path / "map.json"
    local.write_text('{"ref":"abc123"}', encoding="utf-8")
    remote = str(tmp_path / "remote")
    map_store.push(str(local), remote, "abc123")

    dest = tmp_path / "pulled.json"
    got = map_store.pull(remote, "abc123", str(dest))
    assert got is not None
    assert dest.read_text(encoding="utf-8") == '{"ref":"abc123"}'


def test_remote_pull_unknown_ref_returns_none(tmp_path):
    local = tmp_path / "map.json"
    local.write_text('{"ref":"abc123"}', encoding="utf-8")
    remote = str(tmp_path / "remote")
    map_store.push(str(local), remote, "abc123")

    dest = tmp_path / "out.json"
    got = map_store.pull(remote, "a-ref-nobody-recorded", str(dest))
    assert got is None
    assert not dest.exists()


# 远端文件被篡改或缺少校验文件时 pull 抛错且不创建目标文件,
# 防止损坏的 map 落地。
def test_remote_pull_rejects_checksum_mismatch(tmp_path):
    local = tmp_path / "map.json"
    local.write_text('{"ref":"abc123"}', encoding="utf-8")
    remote = tmp_path / "remote"
    map_store.push(str(local), str(remote), "abc123")
    (remote / "abc123.json").write_text(
        '{"ref":"tampered"}', encoding="utf-8")
    dest = tmp_path / "out.json"
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        map_store.pull(str(remote), "abc123", str(dest))
    assert not dest.exists()


def test_remote_pull_rejects_missing_checksum(tmp_path):
    local = tmp_path / "map.json"
    local.write_text('{"ref":"abc123"}', encoding="utf-8")
    remote = tmp_path / "remote"
    map_store.push(str(local), str(remote), "abc123")
    (remote / "abc123.json.sha256").unlink()
    dest = tmp_path / "out.json"
    with pytest.raises(RuntimeError, match="no checksum"):
        map_store.pull(str(remote), "abc123", str(dest))
    assert not dest.exists()


# ref 的路径安全化映射必须避免碰撞(feature/foo 与 feature_foo 不同),
# 并拒绝空 ref。
def test_remote_ref_keys_do_not_collide_on_sanitization():
    assert map_store._key("feature/foo") != map_store._key("feature_foo")
    assert map_store._key("abc123") == "abc123.json"
    with pytest.raises(ValueError, match="requires a recorded git ref"):
        map_store._key("")



class _NoSuchKeyError(Exception):
    pass


# 假 S3 客户端模拟 NoSuchKey;验证对象布局为 maps/<ref>.json 且不写 latest.json。
class _FakeS3:
    class exceptions:
        NoSuchKey = _NoSuchKeyError

    def __init__(self):
        self.store: dict[tuple[str, str], bytes] = {}

    def put_object(self, Bucket, Key, Body):
        self.store[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.store:
            raise self.exceptions.NoSuchKey()
        import io
        return {"Body": io.BytesIO(self.store[(Bucket, Key)])}


def test_s3_push_pull_roundtrip_and_layout(tmp_path, monkeypatch):
    fake = _FakeS3()
    monkeypatch.setattr(map_store, "_s3_client", lambda: fake)
    local = tmp_path / "map.json"
    local.write_text('{"ref":"abc123"}', encoding="utf-8")

    loc = map_store.push(str(local), "s3://my-bucket/ci/ripple-maps", "abc123")
    assert loc == "s3://my-bucket/ci/ripple-maps/maps/abc123.json"
    assert ("my-bucket", "ci/ripple-maps/maps/abc123.json") in fake.store
    assert ("my-bucket", "ci/ripple-maps/maps/latest.json") not in fake.store

    dest = tmp_path / "out.json"
    got = map_store.pull("s3://my-bucket/ci/ripple-maps", "abc123", str(dest))
    assert got == "s3://my-bucket/ci/ripple-maps/maps/abc123.json"
    assert dest.read_text(encoding="utf-8") == '{"ref":"abc123"}'


def test_s3_unknown_ref_returns_none(tmp_path, monkeypatch):
    fake = _FakeS3()
    monkeypatch.setattr(map_store, "_s3_client", lambda: fake)
    local = tmp_path / "map.json"
    local.write_text('{"ref":"abc123"}', encoding="utf-8")
    map_store.push(str(local), "s3://b/p", "abc123")

    dest = tmp_path / "o.json"
    got = map_store.pull("s3://b/p", "nobody-recorded", str(dest))
    assert got is None
    assert not dest.exists()


def test_s3_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(map_store, "_s3_client", lambda: _FakeS3())
    dest = tmp_path / "out.json"
    assert map_store.pull("s3://empty/x", "whatever", str(dest)) is None
    assert not dest.exists()


class _GcsNotFoundError(Exception):
    pass


class _FakeBlob:
    def __init__(self, store, key):
        self._store, self._key = store, key

    def upload_from_string(self, data):
        self._store[self._key] = data

    def download_as_bytes(self):
        if self._key not in self._store:
            raise _GcsNotFoundError()
        return self._store[self._key]


class _FakeGcsBucket:
    def __init__(self, store):
        self._store = store

    def blob(self, key):
        return _FakeBlob(self._store, key)


class _FakeGcs:
    def __init__(self):
        self.store: dict[str, bytes] = {}

    def bucket(self, name):
        return _FakeGcsBucket(self.store)


# GCS 后端同样按 maps/<ref>.json 存储,pull 缺失返回 None 且不写目标文件。
def test_gcs_push_pull_roundtrip(tmp_path, monkeypatch):
    fake = _FakeGcs()
    monkeypatch.setattr(map_store, "_gcs_client", lambda: fake)
    monkeypatch.setattr(map_store, "_gcs_not_found", lambda: _GcsNotFoundError)
    local = tmp_path / "map.json"
    local.write_text('{"ref":"deadbeef"}', encoding="utf-8")

    loc = map_store.push(str(local), "gs://bkt/ripple", "deadbeef")
    assert loc == "gs://bkt/ripple/maps/deadbeef.json"
    assert "ripple/maps/deadbeef.json" in fake.store
    assert "ripple/maps/latest.json" not in fake.store

    dest = tmp_path / "out.json"
    assert map_store.pull("gs://bkt/ripple", "deadbeef", str(dest)) is not None
    assert dest.read_text(encoding="utf-8") == '{"ref":"deadbeef"}'

    got = map_store.pull("gs://bkt/ripple", "unknown", str(tmp_path / "o2.json"))
    assert got is None


def test_gcs_missing_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(map_store, "_gcs_client", lambda: _FakeGcs())
    monkeypatch.setattr(map_store, "_gcs_not_found", lambda: _GcsNotFoundError)
    assert map_store.pull("gs://b/p", "x", str(tmp_path / "o.json")) is None


# 启动本地 ThreadingHTTPServer 测试 HTTP store;端口 0 由系统分配,测试结束后 shutdown。
def _serve(root):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(str(root)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


def test_http_push_pull_by_ref_and_unknown_ref_returns_none(tmp_path):
    httpd, base = _serve(tmp_path / "srv")
    try:
        local = tmp_path / "map.json"
        local.write_text('{"ref":"abc123"}', encoding="utf-8")
        map_store.push(str(local), base, "abc123")

        by_ref = tmp_path / "by_ref.json"
        assert map_store.pull(base, "abc123", str(by_ref)) is not None
        assert by_ref.read_text(encoding="utf-8") == '{"ref":"abc123"}'

        unknown = tmp_path / "unknown.json"
        assert map_store.pull(
            base, "nobody-recorded-this", str(unknown)) is None
        assert not unknown.exists()
    finally:
        httpd.shutdown()


def test_http_pull_missing_returns_none(tmp_path):
    httpd, base = _serve(tmp_path / "empty")
    try:
        dest = tmp_path / "out.json"
        assert map_store.pull(base, "whatever", str(dest)) is None
        assert not dest.exists()
    finally:
        httpd.shutdown()


# 服务端按 MAX_MAP_BYTES 限制 GET 响应大小,超限返回 413。
def test_server_rejects_oversized_get(tmp_path, monkeypatch):
    import urllib.error

    from rippletest.remote import backends

    server_dir = tmp_path / "srv"
    server_dir.mkdir()
    (server_dir / "abc123.json").write_bytes(b"x" * 9)
    monkeypatch.setattr(server, "MAX_MAP_BYTES", 8)
    httpd, base = _serve(server_dir)
    try:
        remote = backends.HTTPStore(base)
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            remote.read("abc123.json")
        assert excinfo.value.code == 413
    finally:
        httpd.shutdown()


# 路径解析需处理查询串与 URL 编码后仍限制在 maps 目录下,
# 拒绝 ..、编码 .. 和目录路径。
def test_server_rejects_path_traversal(tmp_path):
    from rippletest.remote.constants import HTTP_PREFIX

    assert HTTP_PREFIX == "/maps/"
    assert server._resolve(str(tmp_path), "/maps/map.json") is not None
    assert server._resolve(str(tmp_path), "/maps/map.json?x=1") is not None
    assert server._resolve(str(tmp_path), "/maps/../secret") is None
    assert server._resolve(str(tmp_path), "/maps/%2e%2e%2fsecret") is None
    assert server._resolve(str(tmp_path), "/etc/passwd") is None
    assert server._resolve(str(tmp_path), "/maps/") is None


# pull_map_atomic 在写盘前校验 payload;坏 map 抛 ValueError 且不污染 .ripple/map.json。
def test_pull_map_atomic_rejects_bad_payload_without_poisoning_disk(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    bad = tmp_path / "bad.json"
    bad.write_text('{"version": 1, "ref": "abc"}', encoding="utf-8")
    map_store.push(str(bad), str(remote), "abc")

    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(ValueError):
        map_store.pull_map_atomic(
            str(repo), str(remote), "abc", validate_provenance=False)
    assert not (repo / ".ripple" / "map.json").exists()
