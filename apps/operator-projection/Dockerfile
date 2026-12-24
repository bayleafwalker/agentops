# operator-projection/v1 (§0): `operator-projection serve` on 0.0.0.0:8080 as uid/gid 65532.
# Nothing is written at runtime, so the pod runs with readOnlyRootFilesystem. The base is python slim, not
# distroless: the appservice init container uses this image's /bin/sh, cp and chmod to copy the credential
# Secret into the in-memory emptyDir at /run/vuoro/credentials.
#
# docker build --build-arg REGISTRY_COMMIT=$(git rev-parse HEAD) -t operator-projection:<version> apps/operator-projection

FROM python:3.12.14-slim-bookworm@sha256:392307d22300de8b5986851a12d9176dfc0fc073e65bf6523ebd7dcbeb23564e AS patched-base
# Debian's fix for CVE-2026-13221, CVE-2026-42496 and CVE-2026-8376.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade perl-base=5.36.0-7+deb12u4 \
    && rm -rf /var/lib/apt/lists/*

FROM patched-base AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY src ./src
# Install exactly the reviewed runtime lock, including verified wheel hashes.
RUN uv export --locked --no-dev --no-emit-project --format requirements-txt --output-file /tmp/requirements.txt >/dev/null \
    && pip install --no-cache-dir --prefix=/install --require-hashes -r /tmp/requirements.txt \
    && pip install --no-cache-dir --prefix=/install --no-deps .

FROM patched-base
ARG REGISTRY_COMMIT=uncommitted
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=build /install /usr/local
COPY registry.yaml /app/registry.yaml
RUN printf '%s\n' "$REGISTRY_COMMIT" > /app/registry.commit
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["operator-projection"]
CMD ["serve"]
