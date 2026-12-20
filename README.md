# flux-product-studio

[![test](https://github.com/MiroBeh/flux-product-studio/actions/workflows/test.yml/badge.svg)](https://github.com/MiroBeh/flux-product-studio/actions/workflows/test.yml)

Turn plain product photos into on-brand marketing shots with the **FLUX 3.1 Image** editing API from Black Forest Labs.

You drop a folder of product photos in, pick one or more brand scenes ("studio white", "kitchen counter", "outdoor"), and get back the edited images, a before/after contact sheet and a CSV report with cost and latency per image.

It is a small (~150 lines) but realistic integration: async jobs, polling, concurrency limits, retries, moderation handling and cost tracking. These are the parts a customer has to get right before image generation works in production.

## Example

Three mugs, shot on a phone on a kitchen table, each placed in three brand scenes:

```bash
python studio.py input/ --scenes kitchen-counter,outdoor,studio-white
```

![Contact sheet: original phone photo, then kitchen counter, outdoor and studio white](examples/contact-sheet.jpg)

_Left to right: original, kitchen counter, outdoor, studio white._

| Before | After (studio white) |
|---|---|
| <img src="examples/white_mug.jpg" width="300"> | <img src="examples/white_mug_studio-white.jpg" width="300"> |

The real run (20 Dec 2026, FLUX 3.1 Image) took 9 of 9 jobs to `Ready` in 6–14 s each (about 9 s on average), at 21 credits ($0.21) per image, so $1.89 in total.

## How it works

```mermaid
flowchart LR
    A[input/*.jpg] --> B[studio.py]
    S[scenes.yaml<br/>brand presets] --> B
    B -->|POST /v1/flux-3.1-image<br/>prompt + images| API[(BFL API)]
    API -->|id, polling_url, cost| B
    B -->|GET polling_url<br/>until Ready| API
    API -->|result.sample<br/>signed URL, 1 hour| B
    B --> O[output/*.jpg]
    B --> R[report.csv]
    B --> C[contact-sheet.jpg]
```

1. **Load**: each image in `input/` is turned upright, shrunk to at most 2048 px and re-saved as JPEG, which also drops EXIF metadata such as GPS. It is then base64-encoded and sent in `images`. The product stays the reference and the prompt changes only the scene.
2. **Submit**: one request per image × scene to `POST https://api.bfl.ai/v1/flux-3.1-image` with the `x-key` header. The response holds `id`, `polling_url` and the `cost` in credits (1 credit = $0.01).
3. **Poll**: `GET polling_url` while it is `Pending`, `Reasoning` or `Generating`. On `Ready`, download `result.sample` right away, because the signed URL expires after 1 hour.
4. **Report**: every job writes one row to `report.csv`: file, scene, status, latency, credits.

### Production details handled

| Situation | Behaviour |
|---|---|
| Many images | Thread pool, capped at BFL's documented limit of 24 concurrent requests (default 4) |
| `429` rate limit, `500` / `503` | Retry with exponential backoff and jitter |
| Network timeout or dropped connection | Retry with backoff, then mark the job failed and keep going |
| `402` out of credits | Stop the whole batch, keep finished results, mark the rest `skipped` |
| `400` / `422` bad input | Mark the job failed, keep going |
| `Request Moderated` / `Content Moderated` | Record the status in the report, no retry |

## Run it

Needs Python 3.11+ and a BFL API key from [dashboard.bfl.ai](https://dashboard.bfl.ai).

```bash
pip install -r requirements.txt
export BFL_API_KEY=...
python studio.py input/ --scenes studio-white,kitchen-counter
```

Inputs can be `.jpg`, `.png` or `.webp`. iPhone photos are HEIC by default: export them as JPEG, or set the camera to "Most Compatible". Results land in `output/`. Run the tests without an API key (the API is mocked):

```bash
python -m pytest
```

## Brand scenes

Scenes live in `scenes.yaml`, so a brand team can change the look without touching code:

```yaml
studio-white:
  prompt: >
    Place the product on a seamless white studio background with soft
    shadows. Keep the product, its shape, label and colours exactly as they are.
kitchen-counter:
  prompt: >
    Place the product on a light oak kitchen counter in morning light,
    shallow depth of field. Keep the product exactly as it is.
```

## Scaling it to a real customer

What I would change for, say, an e-commerce platform with 5M product images a month:

- **Webhooks instead of polling**: pass `webhook_url` and `webhook_secret`, put the jobs on a queue (SQS, Pub/Sub), and let workers handle the callbacks. Polling 5M jobs wastes requests.
- **Throughput**: 5M a month is about 2 images per second on average, with peaks far higher. That is beyond the shared 24-concurrent limit, so this needs a talk with BFL about higher limits or a dedicated deployment.
- **Store results right away**: copy each result to the customer's own bucket and CDN as soon as it is ready. The signed URLs expire and do not support CORS.
- **Quality gate**: check every output automatically before it goes live (product unchanged, no artefacts, brand colours), with a human review queue for edge cases.
- **Cost control**: budget per batch, using the `cost` field from each response, plus a cache keyed on input image hash + scene prompt, so a re-run costs nothing.
- **Region**: `api.eu.bfl.ai` for EU customers with data-residency requirements.

## Not in this version

LoRA finetuning on a brand style, running the open-weights FLUX 3 Image Klein locally, a web UI and an automatic quality check. These are the next steps.

## License

MIT for the code. Generated images are subject to the [BFL API terms](https://bfl.ai/legal).
