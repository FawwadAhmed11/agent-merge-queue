module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "~> 6.9"

  name = "amq"
  cidr = "10.0.0.0/16"                       # 65k private IPs for the whole network

  azs             = ["us-east-2a", "us-east-2b"]          # 2 data centers; EKS needs at least 2
  private_subnets = ["10.0.1.0/24", "10.0.2.0/24"]        # nodes live here: no public IPs
  public_subnets  = ["10.0.101.0/24", "10.0.102.0/24"]    # only the NAT gateway lives here

  enable_nat_gateway = true    # lets private nodes reach out (pull images), nothing can reach in
  single_nat_gateway = true    # one NAT, not one per AZ: cheaper, but if us-east-2a goes down,
                               # nodes in 2b lose outbound internet too
  enable_dns_hostnames = true  # EKS nodes need DNS names to join the cluster
}