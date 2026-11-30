# Fixture Terraform directory for std-selftest: validated (G1) and fmt-checked (G2), never applied.
variable "name" {
  type    = string
  default = "fixture"
}

output "greeting" {
  value = "Hello, ${var.name}"
}
