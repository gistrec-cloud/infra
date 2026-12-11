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

variable "zone_records" {
  description = <<-EOT
    Records of the whole zones moved to Gcore ("apex": true in geo.json), all
    but the geo A at the apex, which main.tf owns. Live data: the real list
    lives in terraform.tfvars (gitignored). Same names and types form one RRset
    and share a TTL. TXT goes in without the quotes Cloudflare wants: Gcore
    stores the string as given and quotes it itself.
  EOT
  type = list(object({
    zone     = string
    name     = string # FQDN
    type     = string
    content  = string
    ttl      = optional(number, 300)
    priority = optional(number) # MX only
  }))
  default = []

  validation {
    condition = alltrue([
      for r in var.zone_records : !(r.name == r.zone && r.type == "A")
    ])
    error_message = "The apex A record is the geo record in main.tf, not a zone_records entry."
  }

  validation {
    condition = alltrue([
      for r in var.zone_records : (r.type == "MX") == (r.priority != null)
    ])
    error_message = "`priority` is required on MX records and invalid on any other type."
  }

  validation {
    condition = alltrue([
      for r in var.zone_records : r.type != "TXT" || !startswith(r.content, "\"")
    ])
    error_message = "TXT content goes in unquoted: Gcore would serve the quotes as part of the text."
  }
}

variable "rf_countries" {
  description = <<-EOT
    Countries routed to the RF origin. Only RU by default: the point is ТСПУ, not
    geography — a Kazakh or Belarusian client reaches Finland fine.
  EOT
  type        = list(string)
  default     = ["ru"]
}
