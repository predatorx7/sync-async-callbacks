# Every secret is generated here and stored in Secrets Manager. A task gets
# its secrets from there when it starts (see "secrets" in ecs.tf), so no
# secret value is written into a task definition.
#
# The generated values are also in the OpenTofu state. Treat the state as a
# secret. See "Where the secrets live" in README.md.

locals {
  # The format that the service reads: name:api_key:webhook_secret;...
  seed_api_keys = join(";", [
    for name in sort(var.seed_callers) :
    "${name}:${random_password.api_key[name].result}:${local.webhook_secrets[name]}"
  ])

  # A webhook secret is whsec_ followed by the base64-encoded signing key.
  webhook_secrets = {
    for name in var.seed_callers : name => "whsec_${random_bytes.webhook_key[name].base64}"
  }

  # sslmode=require makes both the service (libpq) and dbmate refuse an
  # unencrypted connection.
  database_url = "postgresql://${aws_db_instance.main.username}:${random_password.database.result}@${aws_db_instance.main.address}:5432/${aws_db_instance.main.db_name}?sslmode=require"

  # Each secret is named after the environment variable that receives it.
  secret_values = {
    DATABASE_URL   = local.database_url
    INPUT_HMAC_KEY = random_password.input_hmac_key.result
    SEED_API_KEYS  = local.seed_api_keys
  }
}

# The passwords below have no special characters, so they're safe in a URL
# and between the colons and semicolons of SEED_API_KEYS.

resource "random_password" "database" {
  length  = 32
  special = false
}

resource "random_password" "input_hmac_key" {
  length  = 48
  special = false
}

resource "random_password" "api_key" {
  for_each = var.seed_callers

  length  = 40
  special = false
}

resource "random_bytes" "webhook_key" {
  for_each = var.seed_callers

  length = 32
}

resource "aws_secretsmanager_secret" "this" {
  for_each = toset(["DATABASE_URL", "INPUT_HMAC_KEY", "SEED_API_KEYS"])

  name = "${local.name}/${each.key}"

  # Secrets Manager normally keeps a deleted secret for 7 to 30 days, and the
  # name stays taken for that time, so a destroy followed by an apply would
  # fail. These values can be generated again, so they're deleted at once.
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "this" {
  for_each = aws_secretsmanager_secret.this

  secret_id     = each.value.id
  secret_string = local.secret_values[each.key]
}
