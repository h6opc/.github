# OrbStack Kubernetes ARC Linux runner image for https://github.com/h6opc.
# Override BASE_IMAGE (for example with an Android SDK base image) when building
# specialized Android-capable runners:
#   docker build --platform linux/amd64 \
#     --build-arg BASE_IMAGE=letsolo-actions-runner:android-amd64-v1 \
#     -t h6opc-actions-runner:amd64-v1 arc/
ARG BASE_IMAGE=ghcr.io/actions/actions-runner:latest
FROM ${BASE_IMAGE}

ARG TARGETARCH=amd64
ARG SOPS_VERSION=3.13.3
ARG AGE_VERSION=1.4.0

USER root

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      acl build-essential ca-certificates clang cmake curl docker-buildx docker-compose-v2 docker.io \
      dpkg-dev file gh git git-lfs gnupg jq ninja-build nodejs npm openssh-client openssl \
      pkg-config python3 python3-venv rsync sudo unzip xz-utils zip \
    && case "${TARGETARCH}" in \
         amd64) \
           sops_sha256="e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b"; \
           age_sha256="63d2f666efd5456eff86c956449ecb322f2b6eb6c5a5af4714ebb318650867cd"; \
           ;; \
         arm64) \
           sops_sha256="53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77"; \
           age_sha256="2d6f8a8c3eb30f365103993601a71fce71e57eeccf6a4c43c42192f899eab436"; \
           ;; \
         *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
       esac \
    && curl --fail --silent --show-error --location \
         "https://github.com/getsops/sops/releases/download/v${SOPS_VERSION}/sops-v${SOPS_VERSION}.linux.${TARGETARCH}" \
         -o /tmp/sops \
    && printf '%s  %s\n' "${sops_sha256}" /tmp/sops | sha256sum --check --status \
    && install -m 0755 /tmp/sops /usr/local/bin/sops \
    && rm -f /tmp/sops \
    && curl --fail --silent --show-error --location \
         "https://github.com/FiloSottile/age/releases/download/v${AGE_VERSION}/age-v${AGE_VERSION}-linux-${TARGETARCH}.tar.gz" \
         -o /tmp/age.tar.gz \
    && printf '%s  %s\n' "${age_sha256}" /tmp/age.tar.gz | sha256sum --check --status \
    && tar -xzf /tmp/age.tar.gz -C /tmp \
    && install -m 0755 /tmp/age/age /usr/local/bin/age \
    && install -m 0755 /tmp/age/age-keygen /usr/local/bin/age-keygen \
    && rm -rf /tmp/age /tmp/age.tar.gz \
    && printf 'runner ALL=(ALL) NOPASSWD: ALL\n' > /etc/sudoers.d/runner \
    && chmod 0440 /etc/sudoers.d/runner \
    && rm -rf /var/lib/apt/lists/*

USER runner
