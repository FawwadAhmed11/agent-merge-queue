module "eks" {
  source  = "terraform-aws-modules/eks/aws"
  version = "~> 21.31"

  name = "amq"
  kubernetes_version = "1.36"
  # which stays on standard support ($0.10/hr).

  vpc_id     = module.vpc.vpc_id
  subnet_ids = module.vpc.private_subnets       # nodes and control-plane network interfaces stay private

  # kubectl from your Mac reaches the API over the internet, but only from your IP
  endpoint_public_access       = true
  endpoint_public_access_cidrs = [var.my_ip_cidr]

  # gives the IAM user running terraform admin rights inside the cluster (so kubectl works)
  enable_cluster_creator_admin_permissions = true

  # core add-ons: pod networking, DNS, service routing, and Pod Identity (for the secrets step)
  addons = {
    vpc-cni                = { before_compute = true }
    eks-pod-identity-agent = { before_compute = true }
    kube-proxy             = {}
    coredns                = {}
  }

  eks_managed_node_groups = {
    gvisor = {
      ami_type       = "AL2023_x86_64_STANDARD"
      instance_types = ["t3.medium"]           # 2 vCPU, 4 GiB: enough for a few sandbox pods
      min_size       = 1
      max_size       = 2
      desired_size   = 1
      labels         = { sandbox = "gvisor" }

      # Runs at boot, before the node joins the cluster.
      # The AWS version of k8s/setup-kind-gvisor.sh.
      cloudinit_pre_nodeadm = [
        {
          # 1) install gVisor (same download + checksum as CI)
          content_type = "text/x-shellscript; charset=\"us-ascii\""
          content      = <<-EOT
            #!/bin/bash
            set -euo pipefail
            dnf install -y zstd
            URL=https://storage.googleapis.com/gvisor/releases/release/latest/$(uname -m)
            cd /tmp
            curl -fsSLO "$URL/gvisor.tar.zstd"
            curl -fsSLO "$URL/gvisor.tar.zstd.sha512"
            sha512sum -c gvisor.tar.zstd.sha512
            tar --zstd -xf gvisor.tar.zstd -C /usr/local/bin   # runsc, its shim, gvisor-bin/
            mkdir -p /etc/containerd
            printf '[runsc_config]\n  network = "none"\n' > /etc/containerd/runsc-nonet.toml
          EOT
        },
        {
          # 2) tell containerd about the two runtimes (nodeadm merges this into its config)
          content_type = "application/node.eks.aws"
          content      = <<-EOT
            ---
            apiVersion: node.eks.aws/v1alpha1
            kind: NodeConfig
            spec:
              containerd:
                config: |
                  [plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runsc]
                    runtime_type = 'io.containerd.runsc.v1'
                  [plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runsc-nonet]
                    runtime_type = 'io.containerd.runsc.v1'
                  [plugins.'io.containerd.cri.v1.runtime'.containerd.runtimes.runsc-nonet.options]
                    TypeUrl = 'io.containerd.runsc.v1.options'
                    ConfigPath = '/etc/containerd/runsc-nonet.toml'
          EOT
        }
      ]
    }
  }
}
