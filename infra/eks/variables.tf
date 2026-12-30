variable "my_ip_cidr" {
  type        = string
  description = "Your public IP as a /32, e.g. 203.0.113.7/32. Only this address can reach the cluster API."
}
