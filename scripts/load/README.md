# The first-day load stand

A local copy of the server's shape and a crowd to put on it: people sign up,
sign in, read a lesson, answer its test and send homework, and the reviews go
through the real pipeline with stubbed models. Run it again after a change and
compare the reports.

Nothing leaves the machine: the network is internal, the keys are made up, the
models and the mail server are stubs.

| File | What it does |
|---|---|
| `compose.yaml`, `stand.env` | every service on the same two cores; the crowd and the stubs on the others |
| `stub_models.py`, `stub_control.py` | the model providers: right-shaped answers after a model's delay, the delay can be compressed |
| `stub_mail.py` | the mail server: keeps the letters and their links |
| `seed.py` | the course (17 topics, 255 materials) and groups of students |
| `load.py`, `works.py` | the crowd and the homework it sends |
| `author.py` | an author uploading materials meanwhile |
| `collect.py`, `report.py` | samples of the services; the report, with the check of the money |
| `run.sh` | one measured run from start to report |
| `drain.sh` | lets the queue of reviews run empty between two runs |

## Bring it up

Needs Docker with Compose and at least four cores. From `scripts/load`:

```bash
docker build -t cs-stand:local -f ../../Dockerfile.worker ../..
```

```bash
docker compose up -d --wait postgres redis seaweedfs
```

```bash
docker compose run --rm --no-deps app python -m alembic upgrade head
```

```bash
docker compose up -d && docker compose exec load python /load/seed.py course
```

Other cores: `SERVICE_CORES=0,1 LOAD_CORES=2,3`. Another image: `STAND_IMAGE`.

## Measure

Give every run its own group of students: first attempts, a known balance.

```bash
docker compose exec load python /load/seed.py students q8 --count 200 --units 190
```

```bash
REVIEWS_AT_ONCE=8 docker compose up -d homework-worker
```

```bash
./run.sh q8 1 reviews --group q8 --over 1800 --until 3000 --visitors 5
```

The second argument compresses the models' time: `20` turns a review of two
minutes into six seconds; compress `--over` and `--until` as much. The report
turns the queue's times back. Compressed runs show the queue; memory and
connections that wait for a model show only at `1`. The services' own work is
not compressed, so a compressed run overstates the processor.

The scenarios (`load.py --help`): `signup`, `login`, `lesson` — the whole first
lesson, `reviews` — the homework alone. `--one-address` puts everybody behind
one client address, `--visitors` adds readers who only open pages. The results
land in `./results` (`RESULTS_DIR`), which is not for committing.

## Clean up

```bash
docker compose down -v && rm -rf results
```
