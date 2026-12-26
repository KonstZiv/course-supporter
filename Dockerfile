# Base image pinned by multi-arch digest: python:3.13-slim exactly as built
# into prod by deploys #175-#177 (2026-11-24/25). With the floating tag, every
# new python:3.13-slim on Docker Hub rebuilt all layers on the next deploy:
# deploy #175 took ~20 min instead of ~6 and held +2.7 GB of disk until the
# next one. Update deliberately, in a dedicated PR that changes all four
# "FROM python:" lines in Dockerfile and Dockerfile.worker together; the first
# deploy after it rebuilds every layer (~20 min, needs ~6 GB free on the server).

# ── Build stage ──
FROM python:3.13-slim@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50 AS builder

WORKDIR /build

# Install uv (pinned to v0.13.9 by multi-arch digest; floating :latest invalidated
# the dependency cache layer on prod deployments, causing +1.3 GB disk churn and
# +6 min deploy times, 2026-11-17). Update via a dedicated PR updating both
# Dockerfile and Dockerfile.worker; the first deploy will rebuild the cache layer.
COPY --from=ghcr.io/astral-sh/uv@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d /uv /usr/local/bin/uv

# Install dependencies (cached layer)
COPY pyproject.toml uv.lock .python-version ./
ENV UV_LINK_MODE=copy
# The environment is built at the path it will RUN from, not at the path it
# is built in. ``uv`` writes an absolute interpreter path into the shebang of
# every console script it installs, so an environment created under /build
# and copied to /app leaves every one of them pointing at /build/.venv/bin/
# python -- a path that does not exist in the final image. The scripts are on
# PATH and look fine; running one gives "no such file or directory" naming a
# file that is right there. ``alembic current`` is the one that gets typed by
# hand, and it failed exactly this way; the rest of ``bin/`` was in the same
# state, unnoticed because both CMDs invoke ``python -m``.
ENV UV_PROJECT_ENVIRONMENT=/app/.venv
RUN uv sync --no-dev --frozen --no-install-project

# Copy application code
COPY src/ src/
COPY config/ config/
COPY prompts/ prompts/
COPY migrations/ migrations/
COPY alembic.ini .
COPY scripts/ scripts/

# ── Runtime stage ──
FROM python:3.13-slim@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50

# System dependencies: libpq for psycopg, ffmpeg for ingestion,
# libmagic for security file-type detection (KD14).
#
# libmagic is PINNED to 1:5.47-4 from sid. Trixie ships 1:5.46-5, whose
# ``magic_buffer`` entry point does not recognise a plain zip -- it answers
# ``application/octet-stream`` / ``data`` where ``magic_file`` on the same bytes
# answers ``application/zip`` (Debian #1102577; the cherry-pick in -5 does not
# cover this path). Stage 1 reads every upload through ``magic.from_buffer``, so
# on 5.46 no student archive could pass the door: the whole homework archive
# branch was dead in production while every local check stayed green on the
# host's own libmagic build.
#
# Verified 2026-09-02 against deb.debian.org (vision-rules#17): sid and forky
# both carry 1:5.47-4; trixie-backports carries no ``file`` package at all;
# trixie-updates / trixie-security carry only 1:5.46-5. Installing these two
# from sid pulls exactly two packages and leaves libc6 at trixie's version.
# The exact ``=1:5.47-4`` is deliberate rather than a floating pin: sid moves,
# and a detector that changes under us without a rebuild is precisely the
# failure mode being fixed here.
#
# Remove the pin once trixie itself carries >= 5.47 -- recheck by 2026-12-01.
RUN printf 'Types: deb\nURIs: http://deb.debian.org/debian\nSuites: sid\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.pgp\n' \
        > /etc/apt/sources.list.d/sid.sources \
    && printf 'Package: *\nPin: release a=unstable\nPin-Priority: 100\n\nPackage: libmagic1t64 libmagic-mgc\nPin: release a=unstable\nPin-Priority: 990\n' \
        > /etc/apt/preferences.d/libmagic-sid \
    && apt-get update && apt-get install -y --no-install-recommends \
        libpq5 curl ffmpeg \
        libmagic1t64=1:5.47-4 libmagic-mgc=1:5.47-4 \
    && rm -f /etc/apt/sources.list.d/sid.sources /etc/apt/preferences.d/libmagic-sid \
    && rm -rf /var/lib/apt/lists/*

# JavaScript runtime for yt-dlp (YouTube extraction needs one; the solver scripts
# come from the ``yt-dlp-ejs`` package in the lock). yt-dlp looks for ``deno`` on
# PATH by default, so no flag is passed. BOTH images carry it: this one probes a
# video's duration at intake, the worker downloads the video. Pinned to v2.9.10 by
# multi-arch digest; update via a dedicated PR changing both Dockerfiles together.
# ``deno --version`` is a build-time gate: a binary that cannot run on this base
# fails the build instead of silently dropping formats at runtime.
COPY --from=denoland/deno:bin-2.9.10@sha256:dcadea25f8b10026c9242f00d966e51563ef3adaee5d25cc9d2ae416835980c6 /deno /usr/local/bin/deno
RUN deno --version

RUN groupadd -r app && useradd -r -g app -d /app app
WORKDIR /app
RUN mkdir -p /app/.cache && chown app:app /app/.cache

# Copy virtual environment and application
COPY --from=builder /app/.venv .venv/
COPY --from=builder /build/src src/
COPY --from=builder /build/config config/
COPY --from=builder /build/prompts prompts/
COPY --from=builder /build/migrations migrations/
COPY --from=builder /build/alembic.ini .
COPY --from=builder /build/scripts scripts/

ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONPATH="/app/src"
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV XDG_CACHE_HOME="/app/.cache"

# Build-time format gate (same discipline as ``libreoffice --version`` in
# Dockerfile.worker): a detector that cannot see an accepted format must fail
# the BUILD, not surface months later as a student's rejected submission. It
# runs HERE, in the runtime stage, because only this stage carries the libmagic
# that ships -- a gate in the builder stage would certify the wrong library.
# The script generates its fixtures into a temp dir and removes them within
# this same layer, so nothing it touches reaches the shipped image.
#
# ``--image app`` selects this image's exception list from the single
# ``UNPROVABLE`` table in the script: doc / xls / ppt, each printed with its
# reason. There is no LibreOffice here, so no legacy CDFV2 container can be
# generated; the worker image proves ppt, and doc / xls are unreachable formats
# no policy accepts at all.
RUN python scripts/magic_format_gate.py --image app

USER app

# Identity carrier for the deploy gate. The workflow passes the commit it is
# deploying; the gate then reads this label off every running container and
# compares it with that commit, so a container silently left on an older image
# turns the run red instead of passing unnoticed. The ``unknown`` default is
# deliberate: a build without the arg must fail that comparison rather than
# pass itself off as the target commit.
ARG GIT_SHA=unknown
LABEL org.opencontainers.image.revision=$GIT_SHA

# start-period shares one ceiling with the gate's --wait-timeout in deploy.yml,
# and must not be shorter: compose --wait aborts the moment a container reports
# unhealthy instead of waiting its timeout out (v2.39.1 carries the error
# "container %s is unhealthy"), so a shorter start-period would cap the gate
# below its own budget. Measured cold start on the 2026-09-02 deploy was
# 250-280s from container start to the first successful probe; 600s is the
# ceiling, not the expectation. Detection during normal operation is unchanged:
# the first successful probe ends the start period, after which three failed
# probes 30s apart still mark the container unhealthy within 90s.
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

EXPOSE 8000

# --timeout-worker-healthcheck raises uvicorn's supervisor ping timeout off its
# 5s default. The parent pings each worker over a pipe and kills any that fails
# to answer in time, logging only "Child process died"; on the 2026-09-02 deploy
# that killed 24 consecutive children over 134s before one survived, while three
# containers were importing the application at once. 120s is a ceiling chosen to
# sit well above that contention window, not a measured value — the cause of the
# ping failures is not proven. It costs nothing while workers answer: the timeout
# only bounds how long a genuinely hung worker is left in place.
CMD ["python", "-m", "uvicorn", "course_supporter.api:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "2", "--log-level", "info", \
     "--timeout-worker-healthcheck", "120"]
