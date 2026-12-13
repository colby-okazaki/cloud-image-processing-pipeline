# Cloud Image Processing Pipeline

A distributed batch image-processing pipeline built on AWS. Users upload up to 500 images at a time straight from the browser to S3, each image becomes a job on an SQS queue, and a pool of OpenCV workers processes them in parallel and writes the results back to S3. A React UI shows live progress and a results gallery.

- **Direct-to-S3 uploads:** the API hands out presigned URLs, so image bytes never pass through it.
- **Scales by adding workers:** workers share one queue and hold no state. On one free-tier t3.micro, 3 workers process 799 images/min, 2.0× one worker; see [Benchmarks](#benchmarks).
- **Crash-safe results:** across 205 worker crashes over two 500-image chaos runs, 0 results were lost or duplicated; see [Benchmarks](#benchmarks).
- **Deployed on AWS** (EC2, S3, SQS) by one script, with a least-privilege IAM role and no stored access keys.

> Status: deployed and tested on AWS (us-east-1), and runs end to end locally with LocalStack standing in for S3 and SQS. The laptop benchmarks and chaos tests below ran locally; the AWS benchmark ran on the live deployment. See [TODO.md](TODO.md).

## Tech stack

| Layer | Technology |
|---|---|
| API | Python, FastAPI |
| Workers | Python, OpenCV |
| Queue | AWS SQS (with a dead-letter queue) |
| Object storage | AWS S3 (presigned uploads and downloads) |
| Database | PostgreSQL (source of truth for job state) |
| Cache | Redis (job-status lookups only) |
| Frontend | React, Vite |
| Local dev | Docker Compose, LocalStack (S3 and SQS) |
| Deployment | Docker on a single AWS EC2 instance |

## Architecture

```
React UI ──► FastAPI ──► PostgreSQL (jobs, batches)
   │            │  └──► Redis (status cache)
   │            └──► SQS: one message per image
   │                      │
   └── presigned PUT ──► S3 (uploads) ◄── Worker(s) ──► S3 (results)
```

1. The client asks the API for a batch and receives presigned S3 upload URLs, with each file's type and size signed in (25 MB at most), so S3 rejects anything else. Image bytes go straight to S3, never through the API.
2. The client confirms the upload. The API records the batch and its jobs in PostgreSQL and publishes one SQS message per image.
3. Workers pull messages, process the image, and for each job follow a strict order: **write the result to S3 → update PostgreSQL → delete the SQS message**. A crash at any step leaves the message to be redelivered, and processing is idempotent, so retries are safe.
4. A job gets 3 attempts, counted in PostgreSQL; after that it is marked `failed` with the reason. The SQS dead-letter queue is a backstop for messages no worker manages to claim.
5. The UI polls the status endpoint and shows results when the batch is done.

## API

| Method | Path | Description |
|---|---|---|
| `POST` | `/batches` | Create a batch. Body: `files` (filename, content type, size in bytes), `operation`, `params`. Returns one presigned S3 PUT URL per file. |
| `POST` | `/batches/{id}/confirm` | Call after uploading. Checks each file is in S3 and within the size limit, queues those (one SQS message each), marks files never uploaded `upload_missing` and oversized ones `failed`. Safe to call twice. |
| `GET` | `/batches/{id}` | Batch status, counts per job status, and per-job detail. Cached in Redis for 2 seconds; falls back to PostgreSQL when Redis is unavailable. |
| `GET` | `/batches/{id}/results` | Presigned download URLs for every finished job. |
| `GET` | `/jobs/{id}/result` | Presigned download URL for one job (409 until it is done). |
| `GET` | `/health` | Health check. |

Accepted image types: JPEG, PNG, WebP. Up to 500 files per batch and 25 MB per file, enforced by the API, by S3 (the size is part of the upload URL's signature) and again at confirm. S3 keys are built from batch and job IDs, never from user filenames, and each job's result key is fixed up front so a retried job overwrites its result instead of duplicating it.

Batch status is derived from its jobs: `awaiting_upload` → `processing` → `done`, `partial_failure` or `failed`.

## Worker

Each worker long-polls SQS and handles one job at a time; run more workers to scale (`docker compose up --scale worker=4`). Per message:

1. Claim the job in PostgreSQL (`processing`, attempts + 1). A job that is already finished is skipped and its message deleted, so duplicate deliveries are harmless. A job with no attempts left is marked `failed`.
2. Download the source image from S3 and run the operation with OpenCV. `resize` shrinks the image to fit within `max_width` × `max_height`, keeps the aspect ratio, never upscales, and preserves PNG transparency. JPEGs are turned upright using their EXIF orientation, so phone photos come out the right way up (orientation tags in PNG and WebP files are ignored). A JPEG that will shrink to half its size or less is decoded at 1/2, 1/4 or 1/8 scale instead of in full, which makes the image work about 1.6× faster.
3. Write the result to S3 under the job's fixed result key.
4. Mark the job `done` in PostgreSQL.
5. Delete the SQS message.

**Failure handling**

| Situation | What happens |
|---|---|
| Worker crashes at any step | The message was not deleted, so SQS redelivers it after the visibility timeout. The rerun overwrites the same result key with identical bytes, so a crash between steps 3 and 4 cannot lose or duplicate a result. |
| Transient error (S3, SQS or Postgres unavailable) | Message is retried with exponential backoff (5 s, then 10 s) by shortening its visibility timeout. |
| Out of attempts (3, counted in PostgreSQL when a worker claims the job) | Job is marked `failed` and the message deleted. If the last attempt's worker was killed, the next worker to receive the message marks it instead. |
| Message reaches the dead-letter queue (10 receives without a delete) | SQS counts a receive even when the worker dies before claiming the job, so this can happen to a healthy job when workers keep crashing. Workers sweep the dead-letter queue every 30 s: a job with attempts left goes back to the main queue, anything else is marked `failed`, so every batch finishes. |
| Bad input (corrupt image, image over 64 megapixels, missing source, unknown operation) | Job is marked `failed` with the reason and the message is deleted, since retrying cannot help. |
| Malformed message | Ends up in the dead-letter queue and stays there for inspection. |
| Long-running job | A heartbeat extends the message's visibility every 20 s so another worker does not pick it up. |
| `SIGTERM` (deploy, scale down) | The worker finishes its current job before exiting. |

## Frontend

A React single-page app with no UI or routing libraries.

- **Upload:** drag and drop or pick images, set the target size, then upload. Files go straight to S3 in parallel (6 at a time) with per-file progress bars. Unsupported types and files over 25 MB are skipped in the browser before anything is sent (the API and S3 enforce the same limit).
- **Progress:** the batch page (`#/batches/<id>`, so it can be refreshed or shared) polls the status endpoint every second and stops once the batch finishes. It shows a done/failed progress bar, counts per status, and every job with its attempts and error.
- **Results:** a thumbnail gallery that fills in as jobs finish, with a download link for each image.
- **Errors:** API validation messages, failed uploads (the batch still starts with the files that made it), failed jobs with their reason, partial-failure and all-failed summaries, an unknown batch ID, expired download links, and the API going down mid-batch (the page keeps the last data, retries with backoff and recovers on its own).

## Design trade-offs

Deliberate simplifications for a demo-sized project, and what would change for production:

- **No user accounts.** A batch ID is a random UUID that works like an unguessable link: anyone who has it can see that batch. A real product would add authentication and tie batches to users. For the demo, the security group admits only your IP until you run `public on`, uploads are size-limited by signed URLs, objects expire after 7 days, and a budget alert caps surprises.
- **One EC2 instance.** Postgres and Redis run beside the app, so losing the instance loses job history (images in S3 survive). In production: RDS for Postgres, ElastiCache for Redis, and workers in an Auto Scaling group that scales on SQS queue depth. The workers are already stateless and talk only to SQS, S3 and Postgres, so that needs no code changes.
- **At-least-once, not exactly-once.** SQS can deliver a message twice and a crashed job is redone, so the same image may occasionally be processed twice. That costs some CPU but can never produce a second or different result: result keys are fixed, processing is deterministic, and a finished job is never claimed again.
- **Polling, not push.** The UI polls the status endpoint every second, and a 2-second Redis cache bounds the load on Postgres. WebSockets or server-sent events would cut latency and traffic, at the cost of a stateful connection layer.
- **Confirm holds a lock.** Confirming a batch locks its row while it checks up to 500 files in S3 (16 at a time) and publishes the messages. That makes confirm safe to retry; it takes about 0.4 s for 500 files locally.

## Project layout

```
backend/    FastAPI service
worker/     SQS consumer and OpenCV processing
frontend/   React + Vite UI
infra/      PostgreSQL schema, LocalStack init script, AWS setup script (infra/aws)
scripts/    smoke tests, CI script, benchmark and chaos tests
docs/       raw benchmark results
docker-compose.yml       local development (with LocalStack)
docker-compose.prod.yml  production on EC2 (real S3 and SQS)
```

## Running locally

Requires Docker and Node.js.

```bash
docker compose up --build        # Postgres, Redis, LocalStack, API, worker
cd frontend && npm install && npm run dev
```

- API: http://localhost:8000 (health check at `/health`, docs at `/docs`)
- UI: http://localhost:5173

LocalStack creates the S3 buckets (with CORS for browser uploads) and the SQS queue plus dead-letter queue on startup, so local development costs nothing on AWS.

On the host, Postgres listens on port 5434 and Redis on 6380, to avoid clashing with other local projects. Override with `POSTGRES_HOST_PORT` and `REDIS_HOST_PORT`.

### Tests

Smoke tests use only the Python standard library and run against the Docker stack:

```bash
docker compose up -d --wait
python3 scripts/smoke_test_api.py         # API flow: validation, uploads, confirm, error cases
python3 scripts/smoke_test_pipeline.py 25 # full pipeline: 25 images + 1 corrupt, checks every result
```

Worker unit tests run inside the worker image:

```bash
docker compose run --rm --no-deps -v "$PWD/worker/tests:/app/tests" worker \
  sh -c "pip install -q pytest && python -m pytest -q tests"
```

## Benchmarks

Measured locally on an Apple M3 laptop, with Docker limited to 8 CPUs and 4 GB of RAM shared by every service (LocalStack standing in for S3 and SQS, Postgres, Redis, the API and the workers). Each batch is 500 generated JPEGs at common camera resolutions (2 to 12 megapixels, 685 MB in total) resized to fit 1024 × 1024. Raw results are in [`docs/benchmarks/`](docs/benchmarks/).

**Throughput**: median of 3 runs, timed from the batch being queued to the last job finishing:

| Workers | Median time | Range | Images/min | vs 1 worker |
|---:|---:|---:|---:|---:|
| 1 | 21.6 s | 20.1–32.5 s | 1,390 | 1.0× |
| 2 | 19.6 s | 12.3–21.1 s | 1,528 | 1.1× |
| 4 | 9.2 s | 8.8–14.2 s | **3,268** | **2.4×** |
| 8 | 16.4 s | 9.2–26.0 s | 1,833 | 1.3× |

Throughput peaks at 4 workers. Beyond that, the workers compete for the same 8 CPUs as LocalStack, Postgres and the API, so adding more slows the batch down. On separate machines (real S3 and SQS) the workers would not share those CPUs. Runs vary by up to about 2× on a busy laptop, which is why the table uses the median.

These laptop runs predate the reduced-scale JPEG decoding described under [Worker](#worker); the AWS runs below measure its effect.

**On AWS**: one t3.micro in us-east-1 (2 vCPUs, 1 GB of RAM, standard CPU credits) runs the API, Postgres, Redis, nginx and the workers, with real S3 and SQS. Each run is the first 100 images of the same set, started from the instance itself, with every result downloaded and checked. Median of 3 runs, before and after reduced-scale decoding:

| Workers | Before | After | Range (after) | Gain | After, vs 1 worker |
|---:|---:|---:|---:|---:|---:|
| 1 | 310/min | 400/min | 397–422 | 1.3× | 1.0× |
| 2 (default) | 448/min | 657/min | 648–693 | 1.5× | 1.6× |
| 3 | 528/min | **799/min** | 696–803 | 1.5× | **2.0×** |
| 4 | not run | 795/min | 761–834 | | 2.0× |

Throughput levels off at 3 workers: the instance has 2 vCPUs, and a third worker fills the time the others spend waiting on S3. The default is 2, which leaves more of the 1 GB of memory free for very large images; set `WORKERS=3` in `.env.prod` on the instance for the fastest setting. Raw results: [`docs/benchmarks/aws.json`](docs/benchmarks/aws.json).

**Chaos test**: two runs of the 500-image batch with 4 workers, while a random worker was SIGKILLed every 3 seconds on average and restarted, and workers also crashed on purpose in 5% of jobs right after writing the result to S3 and before updating Postgres (the riskiest window):

| | Run 1 | Run 2 |
|---|---:|---:|
| Worker crashes | 82 | 123 |
| of which between the S3 write and the Postgres update | 28 | 19 |
| Jobs retried | 35 | 23 |
| Jobs completed | 500 | 499 |
| Jobs failed at the 3-attempt limit (crashed on all 3, reported with the reason) | 0 | 1 |
| Jobs lost (never finished) | **0** | **0** |
| Jobs completed twice, or extra result files | **0** | **0** |
| Results differing from a crash-free run (byte for byte) | **0** | **0** |

The first version of this test found two bugs, both fixed: the retry limit counted SQS deliveries rather than real attempts, so workers killed before starting a job used up its retries; and a job that reached the dead-letter queue stayed "processing" forever, so its batch never finished. See [Failure handling](#worker).

To reproduce:

```bash
docker compose up -d --wait
docker compose run --rm --no-deps -v "$PWD/scripts:/scripts:ro" -v /tmp/bench-images:/out \
  worker python /scripts/gen_images.py 500 /out
python3 scripts/bench.py throughput /tmp/bench-images --workers 1 2 4 8 --repeat 3
python3 scripts/bench.py chaos /tmp/bench-images --workers 4 --kill-every 3 --crash-rate 0.05

# against the AWS deployment
API_URL=http://<instance-ip>/api python3 scripts/bench.py once /tmp/bench-images --count 100
```

## Deploying to AWS

Everything runs on one EC2 instance with real S3 and SQS, sized for the free tier:

```
Browser ──► EC2 (free-tier micro, Docker Compose)
   │          nginx :80 ── UI, and /api ──► FastAPI ──► Postgres, Redis
   │                                           │
   │                                           ▼
   │                                    SQS jobs queue ──► DLQ (backstop, swept by workers)
   │                                           │
   │                                         Worker
   │                                           │
   └── presigned PUT / GET ──► S3 uploads, S3 results
```

- [`docker-compose.prod.yml`](docker-compose.prod.yml): Postgres and Redis stay inside Docker's network (no host ports), nginx serves the built UI and proxies `/api`, so the API needs no CORS. Containers restart on failure and on reboot.
- **No access keys anywhere.** The instance has an IAM role limited to the two buckets, the jobs queue and its dead-letter queue, and the containers get temporary credentials from it. (The instance's metadata hop limit is set to 2 so containers can reach it.)
- S3 buckets block all public access; the browser only reaches them through presigned URLs, and CORS allows only the app's own address. Objects expire after 7 days.
- The security group allows SSH and HTTP from your IP only, until you open the UI with `public on`.

[`infra/aws/pipeline-aws.sh`](infra/aws/pipeline-aws.sh) creates and removes all of it with the AWS CLI. Every command can be rerun safely.

```bash
aws login                                        # or: aws configure
infra/aws/pipeline-aws.sh budget you@example.com # email alert once anything costs money, first
infra/aws/pipeline-aws.sh up                     # buckets, queues, IAM role, instance; prints the URL
infra/aws/pipeline-aws.sh status                 # instance state, URL, queue depths
infra/aws/pipeline-aws.sh deploy [git-ref]       # pull and rebuild on the instance
infra/aws/pipeline-aws.sh public on|off          # open the UI to anyone for a demo, or close it again
infra/aws/pipeline-aws.sh start [hours]          # turn the instance on; it turns itself off after 2 hours
infra/aws/pipeline-aws.sh stop                   # turn it off now
infra/aws/pipeline-aws.sh cpu standard|unlimited # CPU credit mode, e.g. unlimited for a benchmark
infra/aws/pipeline-aws.sh down                   # delete everything (keeps the budget)
```

Tested on a real account: `up` created everything, and `API_URL=http://<instance-ip>/api python3 scripts/smoke_test_api.py` passes against the live API. That includes S3 refusing an upload larger than the length signed into its URL, which LocalStack cannot check.

The first `up` takes about 15 minutes while the instance installs Docker and builds the images; its setup log is at `/var/log/pipeline-setup.log` (`infra/aws/pipeline-aws.sh ssh`). Defaults: region `us-east-1`, the micro instance type the account's free tier covers (`t3.micro`, or `t2.micro` on older accounts), deploys `main`. Override with `AWS_REGION`, `INSTANCE_TYPE` and `DEPLOY_REF`.

**Auto-stop:** the instance is meant to be off unless it is being used. `start` turns it on for 2 hours, `start 5` for 5, and running `start` again while it is on resets the timer. The timer is set by the instance itself on every boot, so it works without an SSH connection and also after a start from the AWS console (which reuses the last number of hours). Shutting down stops the instance and keeps its disk, so the app and its data are back on the next `start`, at a new address. Only the address you run `start` from can open the app, so it may not load on work, school or VPN networks that keep changing your address.

**Cost:** built to stay inside the AWS Free Tier. One micro instance running 24/7 uses about 744 of the 750 free instance hours and public IPv4 hours a month, and its 20 GB disk is under the 30 GB limit. The instance uses standard CPU credits, so heavy load slows it down rather than adding CPU charges. A new instance starts with no credits and spends what it earns on the first build, then runs at its 10% baseline and earns 12 credits an hour (each one is a minute of a full vCPU). Use `cpu unlimited` for a benchmark and `cpu standard` afterwards. Objects expire after 7 days, and SQS stays far below its million free requests. Accounts opened since July 2025 on the Free plan pay nothing; usage comes out of the free credits. The `budget` alert emails at the first cent of real spend. Outside the free tier, it costs about $10/month. Run `down` when you're done.
