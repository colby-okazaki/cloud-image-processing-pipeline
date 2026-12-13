# Cloud Image Processing Pipeline — Todo List

## Setup / Local Dev
- [x] Scaffold FastAPI backend project structure
- [x] Scaffold React frontend project structure
- [x] Set up Docker Compose for local dev
- [x] Set up LocalStack to simulate S3 + SQS locally (avoid AWS cost during dev)
- [x] Design PostgreSQL schema: jobs, batch items, status, timestamps, result locations

## Backend — Core API
- [x] POST endpoint: create upload session for a batch
- [x] Generate presigned S3 upload URLs (do NOT proxy image bytes through FastAPI)
- [x] POST endpoint: confirm uploads completed, create job + batch-item records in PostgreSQL
- [x] Publish one SQS message per image job
- [x] GET endpoint: job/batch status (reads from PostgreSQL, Redis as cache in front)
- [x] GET endpoint: fetch/download processed results

## Worker
- [x] Build worker process that pulls jobs from SQS
- [x] Implement first OpenCV operation (e.g., resize)
- [ ] Implement second OpenCV operation (e.g., face/object detection) — optional/stretch
- [x] Write processed results back to S3
- [x] Apply JPEG EXIF orientation, so phone photos are not sideways
- [x] Update job status in PostgreSQL AFTER successful S3 result write
- [x] Delete/ack SQS message ONLY AFTER PostgreSQL update succeeds (strict ordering: S3 → Postgres → SQS ack)
- [x] Containerize worker with Docker

## Reliability
- [x] Add retry logic for failed jobs
- [x] Configure SQS visibility timeout correctly
- [x] Add dead-letter queue for jobs that repeatedly fail (maxReceiveCount 10 as a backstop; attempts limited to 3 in Postgres; workers sweep the DLQ)
- [x] Make processing idempotent (safe to reprocess without corrupting/duplicating results)
- [x] Add Redis caching for job-status lookups — cache only, PostgreSQL must remain correct source of truth if Redis is down/cleared

## Frontend
- [x] Build upload UI (request presigned URLs, upload batch directly to S3)
- [x] Build live job/batch progress view (polling status endpoint)
- [x] Build results gallery/download view
- [x] Basic error states (failed job, partial batch failure)

## AWS Deployment (real, not LocalStack)
Scripted in `infra/aws/pipeline-aws.sh` and `docker-compose.prod.yml`; deployed to a real account (us-east-1, Free plan) in Dec 2026.
- [x] Create real S3 bucket
- [x] Create real SQS queue (+ dead-letter queue)
- [x] Set up AWS Budget alert (zero-spend: emails at $0.01) before deploying anything real
- [x] Launch single free-tier EC2 instance (t2.micro/t3.micro)
- [x] Deploy API + worker containers on EC2 via Docker
- [x] Point frontend at deployed API, verify end-to-end on real AWS (smoke test passes; 100-image batches verified)
- [x] Confirm nothing is left running 24/7 unintentionally after testing (the instance turns itself off 2 hours after each start)

## Testing / Chaos Test
Local (LocalStack) and AWS results are in the README's Benchmarks section.
- [x] Run a real batch (e.g., several hundred images) end-to-end
- [x] Chaos test: kill worker(s) mid-batch generally, verify no lost/duplicated results
- [x] Specifically test crash BETWEEN S3 result write and PostgreSQL update (the race condition flagged in review) — confirm it's handled correctly
- [x] Record exact numbers from chaos test (crashes, retries, jobs lost/duplicated) for resume bullet
- [x] Measure throughput (images processed per minute/second)
- [x] Measure worker scaling on AWS, before and after reduced-scale JPEG decoding

## Polish / Wrap-up
- [x] Write README (architecture, how to run locally, how it's deployed)
- [ ] Record short demo video/gif as backup
- [ ] Write final 3 resume bullets using real measured numbers
- [ ] Tear down / stop AWS resources if not actively demoing
