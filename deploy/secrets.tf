# Every secret is generated here and stored only in the OpenTofu state.
# The state is a local file, so treat terraform.tfstate as a secret.

locals {
  callers = toset(["demo", "partner"])

  # The format that the service reads: name:api_key:webhook_secret;...
  seed_api_keys = join(";", [
    for name in sort(local.callers) :
    "${name}:${random_password.api_key[name].result}:${local.webhook_secrets[name]}"
  ])

  # A webhook secret is whsec_ followed by the base64-encoded signing key.
  webhook_secrets = {
    for name in local.callers : name => "whsec_${random_bytes.webhook_key[name].base64}"
  }
}

# The passwords below have no special characters, so they're safe in a URL,
# in an env file, and between the colons and semicolons of SEED_API_KEYS.

resource "random_password" "api_key" {
  for_each = local.callers
  length   = 40
  special  = false
}

resource "random_bytes" "webhook_key" {
  for_each = local.callers
  length   = 32
}

resource "random_password" "input_hmac_key" {
  length  = 48
  special = false
}

resource "random_password" "postgres" {
  length  = 32
  special = false
}

resource "random_password" "grafana_admin" {
  length  = 24
  special = false
}
