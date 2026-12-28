#!/usr/bin/env bash
# Creates a local kind cluster with gVisor available as RuntimeClass "gvisor".
# Needs: kind, kubectl, and gVisor installed on this machine (/usr/bin/runsc).
set -euo pipefail
NODE=amq-control-plane

# The kind node is a separate "machine" (a container): it can't see Lima's files
# unless we mount them in. Mount the project parent (repo, demo-site, workspaces)
# at the SAME path, so a path means the same thing on Lima and inside the node.
ROOT="$(cd .. && pwd)"
cat > /tmp/kind-amq.yaml <<CFG
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
    extraMounts:
      - hostPath: $ROOT
        containerPath: $ROOT
CFG
kind create cluster --name amq --config /tmp/kind-amq.yaml

# kind's node is a container with its own containerd: copy gVisor into it
docker cp /usr/bin/runsc "$NODE":/usr/local/bin/runsc
docker cp /usr/bin/containerd-shim-runsc-v1 "$NODE":/usr/local/bin/containerd-shim-runsc-v1
docker cp /usr/bin/gvisor-bin "$NODE":/usr/local/bin/gvisor-bin   # sentry + helpers runsc looks for

# register the runsc runtime with containerd (config format v2), then reload it
docker exec "$NODE" bash -c 'cat >> /etc/containerd/config.toml <<CFG

[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc]
  runtime_type = "io.containerd.runsc.v1"
CFG'
# second runtime: gVisor with no network stack (runsc network=none)
docker exec "$NODE" bash -c 'cat > /etc/containerd/runsc-nonet.toml <<CFG
[runsc_config]
  network = "none"
CFG
cat >> /etc/containerd/config.toml <<CFG

[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc-nonet]
  runtime_type = "io.containerd.runsc.v1"
[plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runsc-nonet.options]
  TypeUrl = "io.containerd.runsc.v1.options"
  ConfigPath = "/etc/containerd/runsc-nonet.toml"
CFG'
docker exec "$NODE" systemctl restart containerd

kubectl wait --for=condition=Ready "node/$NODE" --timeout=120s
kubectl apply -f k8s/runtimeclass.yaml -f k8s/runtimeclass-nonet.yaml -f k8s/deny-all.yaml
echo "ready: RuntimeClasses gvisor and gvisor-nonet, plus default-deny for app=sandbox pods"