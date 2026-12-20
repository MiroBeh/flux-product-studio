import base64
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


def jpeg_bytes(color, size=(64, 64), exif=None):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", **({"exif": exif} if exif else {}))
    return buf.getvalue()


def fake_api(monkeypatch, responses):
    """Replace the network: API calls answer from `responses` in order. Returns the sent calls."""
    responses, sent = iter(responses), []

    def fake_request(method, url, **kwargs):
        sent.append((method, url, kwargs))
        return next(responses)

    monkeypatch.setenv("BFL_API_KEY", "test-key")
    monkeypatch.setattr(studio.requests, "request", fake_request)
    monkeypatch.setattr(studio.requests, "get", lambda url, **kw: FakeResponse(content=jpeg_bytes("white")))
    monkeypatch.setattr(studio.time, "sleep", lambda s: None)
    return sent


def submitted(cost=3):
    return FakeResponse(json={"id": "abc", "polling_url": "https://poll/abc", "cost": cost})


READY = FakeResponse(json={"status": "Ready", "result": {"sample": "https://signed/abc.jpg"}})


def test_batch_retries_rate_limit_and_writes_results(tmp_path, monkeypatch):
    """One rotated phone-style photo: submit hits a 429 first, polling goes Pending -> Ready."""
    input_dir, out_dir = tmp_path / "input", tmp_path / "output"
    input_dir.mkdir()
    exif = Image.Exif()
    exif[0x0112] = 6  # orientation: rotate 90°, as phones write it
    (input_dir / "mug.jpg").write_bytes(jpeg_bytes("gray", size=(3000, 100), exif=exif))
    sent = fake_api(monkeypatch, [
        FakeResponse(429), submitted(), FakeResponse(json={"status": "Pending"}), READY,
    ])

    rows = studio.main([str(input_dir), "--scenes", "studio-white", "--out", str(out_dir)])

    assert [r["status"] for r in rows] == ["Ready"]
    body = sent[1][2]["json"]
    assert set(body) == {"prompt", "images"}  # the API rejects unknown fields
    sent_image = Image.open(io.BytesIO(base64.b64decode(body["images"][0])))
    assert sent_image.height == studio.MAX_INPUT_PX and sent_image.width < 100  # upright, shrunk
    assert not sent_image.getexif()  # no metadata (GPS) leaves the machine
    assert all(kw["headers"]["x-key"] == "test-key" for _, _, kw in sent)
    assert (out_dir / "mug_studio-white.jpg").exists()
    assert (out_dir / "contact-sheet.jpg").exists()
    report = list(csv.DictReader(open(out_dir / "report.csv")))
    assert report[0]["credits"] == "3" and report[0]["output"] == "mug_studio-white.jpg"


def test_out_of_credits_stops_batch_and_keeps_finished_results(tmp_path, monkeypatch):
    input_dir, out_dir = tmp_path / "input", tmp_path / "output"
    input_dir.mkdir()
    for name in ["a.jpg", "b.jpg", "c.jpg"]:
        (input_dir / name).write_bytes(jpeg_bytes("gray"))
    fake_api(monkeypatch, [submitted(), READY, FakeResponse(402)])

    rows = studio.main([str(input_dir), "--scenes", "outdoor", "--out", str(out_dir), "--workers", "1"])

    report = list(csv.DictReader(open(out_dir / "report.csv")))
    assert [(r["input"], r["status"]) for r in report] == [
        ("a.jpg", "Ready"),
        ("b.jpg", "skipped: out of credits"),
        ("c.jpg", "skipped: out of credits"),
    ]
    assert len(rows) == 3 and (out_dir / "a_outdoor.jpg").exists()


def test_network_error_marks_job_failed_instead_of_crashing(tmp_path, monkeypatch):
    input_dir, out_dir = tmp_path / "input", tmp_path / "output"
    input_dir.mkdir()
    (input_dir / "mug.jpg").write_bytes(jpeg_bytes("gray"))
    fake_api(monkeypatch, [])

    def offline(*args, **kwargs):
        raise studio.requests.ConnectionError()

    monkeypatch.setattr(studio.requests, "request", offline)

    rows = studio.main([str(input_dir), "--scenes", "outdoor", "--out", str(out_dir)])

    assert rows[0]["status"] == "failed: ConnectionError"
    assert (out_dir / "report.csv").exists()
