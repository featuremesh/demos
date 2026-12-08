# The audit runner: Linux (the featuremesh wheels are manylinux), Python 3.12, the locked packages,
# Rust (the serving bench builds the hand-written service and the load driver from the wheel), and uv (the
# ranking and feed suites start their Python model service with `uv run --script`).
#   docker build -f runner/Dockerfile --build-arg VERSION=0.4.2 -t featuremesh-audit:0.4.2 .
FROM python:3.12-bookworm
ARG VERSION
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain stable
ENV PATH=/root/.cargo/bin:$PATH
COPY lock/${VERSION}/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir rust-just==1.40.0 uv==0.9.18 && python -m pip install --no-cache-dir --require-hashes --only-binary :all: -r /tmp/requirements.txt
WORKDIR /demos/audit
