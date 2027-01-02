variable "gcore_permanent_api_token" {
  description = "Gcore permanent API token. From the environment: TF_VAR_gcore_permanent_api_token (.envrc → 1Password)."
  type        = string
  sensitive   = true
}

variable "host_ips" {
  description = <<-EOT
    Fleet hosts: inventory hostname => public IPv4. Duplicated from terraform/dns
    on purpose — the two modules have separate states and no remote backend to
    share outputs through. Keep both in sync when a host moves. Must hold both
    sides named in geo.json.
  EOT
  type        = map(string)
}

variable "geodns_enabled" {
  description = "Route by country instead of returning each domain's origin from geo.json."
  type        = bool
  default     = false
  nullable    = false
}

variable "rf_countries" {
  description = <<-EOT
    Countries routed to the RF origin. Only RU by default: the point is ТСПУ, not
    geography — a Kazakh or Belarusian client reaches Finland fine.
  EOT
  type        = list(string)
  default     = ["ru"]
}
