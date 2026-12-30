# One secret, readable by exactly one Kubernetes service account, through EKS Pod Identity.
# No AWS keys inside any pod or image: the pod gets short-lived credentials for this role only.

resource "aws_secretsmanager_secret" "demo" {
  name                    = "amq/demo-api-key"
  recovery_window_in_days = 0          # delete immediately on destroy (otherwise the name is reserved for 7+ days)
}

resource "aws_secretsmanager_secret_version" "demo" {
  secret_id     = aws_secretsmanager_secret.demo.id
  secret_string = "demo-value-not-a-real-key"
}

# The role a pod can "become". Only the EKS Pod Identity service may assume it.
resource "aws_iam_role" "secret_reader" {
  name = "amq-secret-reader"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
    }]
  })
}

# Least privilege: read THIS secret, nothing else.
resource "aws_iam_role_policy" "read_one_secret" {
  name = "read-demo-secret"
  role = aws_iam_role.secret_reader.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue"]
      Resource = aws_secretsmanager_secret.demo.arn
    }]
  })
}

# Link: pods using service account default/secret-reader get this role.
resource "aws_eks_pod_identity_association" "secret_reader" {
  cluster_name    = module.eks.cluster_name
  namespace       = "default"
  service_account = "secret-reader"
  role_arn        = aws_iam_role.secret_reader.arn
}
