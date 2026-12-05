# OrbStack Kubernetes ARC Runner Setup (`h6opc`)

This directory defines the self-hosted Linux runner image and Actions Runner Controller (ARC) scale set configuration for `https://github.com/h6opc`.

## Prerequisites

1. OrbStack Kubernetes enabled on the build host with `arc-systems` controller installed.
2. Persistent cache directories created on the host volume:

```bash
mkdir -p /Volumes/H003-R04T-APFS/ci-cache/{actions-tools/linux-amd64,go-build,go-mod,npm,pip,pub/linux-amd64,gradle/linux-amd64,terraform-plugins/linux-amd64}
```

3. The shared `idy-orbstack-arc` GitHub App installed on `https://github.com/h6opc` with **Organization → Self-hosted runners: Read and write** permission, stored as a Kubernetes secret named `h6opc-arc-app` in the `arc-runners` namespace:

```bash
kubectl create namespace arc-runners --dry-run=client -o yaml | kubectl apply -f -
kubectl -n arc-runners create secret generic h6opc-arc-app \
  --from-literal=github_app_id="<APP_ID>" \
  --from-literal=github_app_installation_id="<INSTALLATION_ID>" \
  --from-file=github_app_private_key=/path/to/idy-orbstack-arc.pem
```

## Build the Runner Image

For general Linux CI/CD (Go, Terraform, Node, Debian packaging, SOPS/age, Docker DinD):

```bash
docker build --platform linux/amd64 -t h6opc-actions-runner:amd64-v1 arc/
```

To layer on top of the unified toolchain base image (including Go, Node, Flutter, Android SDK, Bazel, Rust, and Docker):

```bash
docker build --platform linux/amd64 \
  --build-arg BASE_IMAGE=idy-actions-runner:unified-v9-amd64-ci-tools-v1 \
  -t h6opc-actions-runner:amd64-v1 arc/
```

## Install / Upgrade the Runner Scale Set

```bash
helm upgrade --install h6opc-orbstack-amd64 \
  oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set \
  --version 0.15.1 \
  --namespace arc-runners \
  --values arc/values.yaml
```

`values.yaml` targets the `Default` runner group (with `allows_public_repositories: false` so only private `h6opc/*` repositories can schedule jobs on self-hosted runners).
