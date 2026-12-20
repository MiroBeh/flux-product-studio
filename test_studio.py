import csv
import io

from PIL import Image

import studio


class FakeResponse:
    def __init__(self, status_code=200, json=None, content=b""):
        self.status_code, self._json, self.content, self.text = status_code, json, content, ""

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise studio.requests.HTTPError(response=self)


def jpeg_bytes(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, "JPEG")
    return buf.getvalue()


def test_batch_retries_rate_limit_and_writes_results(tmp_path, monkeypatch):
    """One image, one scene: submit hits a 429 first, polling goes Pending -> Ready."""
    input_dir, out_dir = tmp_path / "input", tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mug.jpg").write_bytes(jpeg_bytes("gray"))

    api_responses = iter([
        FakeResponse(429),
        FakeResponse(json={"id": "abc", "polling_url": "https://poll/abc", "cost": 3}),
        FakeResponse(json={"status": "Pending"}),
        FakeResponse(json={"status": "Ready", "result": {"sample": "https://signed/abc.jpg"}}),
    ])
    sent = []

    def fake_request(method, url, **kwargs):
        sent.append((method, url, kwargs))
        return next(api_responses)

    monkeypatch.setenv("BFL_API_KEY", "test-key")
    monkeypatch.setattr(studio.requests, "request", fake_request)
    monkeypatch.setattr(studio.requests, "get", lambda url, **kw: FakeResponse(content=jpeg_bytes("white")))
    monkeypatch.setattr(studio.time, "sleep", lambda s: None)

    rows = studio.main([str(input_dir), "--scenes", "studio-white", "--out", str(out_dir)])

    assert [r["status"] for r in rows] == ["Ready"]
    assert sent[1][2]["json"]["seed"] == 42
    assert sent[1][2]["json"]["input_image"]  # base64 image was sent
    assert all(kw["headers"]["x-key"] == "test-key" for _, _, kw in sent)
    assert (out_dir / "mug_studio-white.jpg").exists()
    assert (out_dir / "contact-sheet.jpg").exists()
    report = list(csv.DictReader(open(out_dir / "report.csv")))
    assert report[0]["credits"] == "3" and report[0]["output"] == "mug_studio-white.jpg"
