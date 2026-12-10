"""#124 P3: workers use coordinator-issued presigned URLs, never static S3 keys."""

from worker.common.storage import (
    get_presigned,
    presign_job_objects,
    put_presigned,
)


class _Response:
    status_code = 200
    content = b"payload"

    def raise_for_status(self):
        return None

    def json(self):
        return {"urls": [{"key": "packages/j1/a.txt", "url": "http://minio.local/put"}]}


class _Client:
    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, json=None):
        self.calls.append(("post", url, headers, json))
        return _Response()

    def get(self, url):
        self.calls.append(("get", url))
        return _Response()

    def put(self, url, content=None):
        self.calls.append(("put", url, content))
        return _Response()


def test_presign_job_objects_sends_claim_token_and_returns_key_map():
    client = _Client()
    urls = presign_job_objects(
        "http://coordinator/api/v1/",
        "node-key",
        "j1",
        [{"key": "packages/j1/a.txt", "method": "put"}],
        claim_token="claim-1",
        http_client=client,
    )
    assert urls == {"packages/j1/a.txt": "http://minio.local/put"}
    method, url, headers, body = client.calls[0]
    assert method == "post"
    assert url == "http://coordinator/api/v1/jobs/j1/presign"
    assert headers == {"Authorization": "Bearer node-key"}
    assert body == {
        "objects": [{"key": "packages/j1/a.txt", "method": "put"}],
        "claim_token": "claim-1",
    }


def test_presigned_get_and_put_use_plain_http():
    client = _Client()
    assert get_presigned("http://minio.local/get", client) == b"payload"
    put_presigned("http://minio.local/put", b"payload", client)
    assert client.calls[0] == ("get", "http://minio.local/get")
    assert client.calls[1] == ("put", "http://minio.local/put", b"payload")
