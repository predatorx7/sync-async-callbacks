# A VPC across two zones. The public subnets hold the load balancer and the
# NAT gateways. The private subnets hold the tasks, the database, and the
# cache, none of which has a public address.

data "aws_availability_zones" "available" {
  state = "available"
}

locals {
  zones = slice(data.aws_availability_zones.available.names, 0, 2)

  # With a /16: 10.0.0.0/24 and 10.0.1.0/24 are public, 10.0.16.0/20 and
  # 10.0.32.0/20 are private. Each task takes one private address.
  public_cidrs  = [for i in range(2) : cidrsubnet(var.vpc_cidr, 8, i)]
  private_cidrs = [for i in range(2) : cidrsubnet(var.vpc_cidr, 4, i + 1)]

  nat_count = var.nat_gateway_per_zone ? 2 : 1
}

resource "aws_vpc" "main" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = { Name = local.name }
}

resource "aws_internet_gateway" "main" {
  vpc_id = aws_vpc.main.id

  tags = { Name = local.name }
}

resource "aws_subnet" "public" {
  count = 2

  vpc_id            = aws_vpc.main.id
  availability_zone = local.zones[count.index]
  cidr_block        = local.public_cidrs[count.index]

  tags = { Name = "${local.name}-public-${local.zones[count.index]}" }
}

resource "aws_subnet" "private" {
  count = 2

  vpc_id            = aws_vpc.main.id
  availability_zone = local.zones[count.index]
  cidr_block        = local.private_cidrs[count.index]

  tags = { Name = "${local.name}-private-${local.zones[count.index]}" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.main.id

  tags = { Name = "${local.name}-public" }
}

resource "aws_route" "public_internet" {
  route_table_id         = aws_route_table.public.id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.main.id
}

resource "aws_route_table_association" "public" {
  count = 2

  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

# --- Outbound internet for the private subnets. The delivery worker sends
# callbacks to any public host, and every task reaches ECR, CloudWatch,
# Secrets Manager, and X-Ray this way: there are no VPC endpoints.

resource "aws_eip" "nat" {
  count = local.nat_count

  domain = "vpc"

  tags = { Name = "${local.name}-nat-${local.zones[count.index]}" }
}

resource "aws_nat_gateway" "main" {
  count = local.nat_count

  allocation_id = aws_eip.nat[count.index].id
  subnet_id     = aws_subnet.public[count.index].id

  tags = { Name = "${local.name}-${local.zones[count.index]}" }

  depends_on = [aws_internet_gateway.main]
}

resource "aws_route_table" "private" {
  count = 2

  vpc_id = aws_vpc.main.id

  tags = { Name = "${local.name}-private-${local.zones[count.index]}" }
}

# With one NAT gateway, both private subnets route through it. With two, each
# subnet uses the gateway in its own zone.
resource "aws_route" "private_nat" {
  count = 2

  route_table_id         = aws_route_table.private[count.index].id
  destination_cidr_block = "0.0.0.0/0"
  nat_gateway_id         = aws_nat_gateway.main[var.nat_gateway_per_zone ? count.index : 0].id
}

resource "aws_route_table_association" "private" {
  count = 2

  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private[count.index].id
}

# --- Security groups. Every rule is a row in one of the two tables below, so
# the whole firewall reads in one place. A group with no ingress row accepts
# no inbound traffic.

locals {
  security_groups = {
    alb             = "Load balancer: HTTP and HTTPS from the internet."
    api             = "API tasks: inbound only from the load balancer."
    compute-worker  = "Compute worker tasks: no inbound traffic."
    delivery-worker = "Delivery worker tasks: no inbound traffic."
    database        = "PostgreSQL: inbound only from the tasks."
    cache           = "Valkey: inbound only from the API and the compute worker."
  }

  # to: the group that accepts the traffic. Exactly one of from (a group) and
  # cidr is set.
  ingress_rules = {
    alb-http-from-internet        = { to = "alb", port = 80, from = null, cidr = "0.0.0.0/0" }
    alb-https-from-internet       = { to = "alb", port = 443, from = null, cidr = "0.0.0.0/0" }
    api-from-alb                  = { to = "api", port = 8000, from = "alb", cidr = null }
    database-from-api             = { to = "database", port = 5432, from = "api", cidr = null }
    database-from-compute-worker  = { to = "database", port = 5432, from = "compute-worker", cidr = null }
    database-from-delivery-worker = { to = "database", port = 5432, from = "delivery-worker", cidr = null }
    cache-from-api                = { to = "cache", port = 6379, from = "api", cidr = null }
    cache-from-compute-worker     = { to = "cache", port = 6379, from = "compute-worker", cidr = null }
  }

  # from: the group that sends the traffic. Exactly one of to (a group) and
  # cidr is set. The tasks reach the internet only on port 443: callbacks must
  # use HTTPS on port 443 outside dev, and so do the AWS APIs and the image
  # registries. The delivery worker doesn't use the cache.
  egress_rules = {
    alb-to-api                  = { from = "alb", port = 8000, to = "api", cidr = null }
    api-to-database             = { from = "api", port = 5432, to = "database", cidr = null }
    api-to-cache                = { from = "api", port = 6379, to = "cache", cidr = null }
    api-to-https                = { from = "api", port = 443, to = null, cidr = "0.0.0.0/0" }
    compute-worker-to-database  = { from = "compute-worker", port = 5432, to = "database", cidr = null }
    compute-worker-to-cache     = { from = "compute-worker", port = 6379, to = "cache", cidr = null }
    compute-worker-to-https     = { from = "compute-worker", port = 443, to = null, cidr = "0.0.0.0/0" }
    delivery-worker-to-database = { from = "delivery-worker", port = 5432, to = "database", cidr = null }
    delivery-worker-to-https    = { from = "delivery-worker", port = 443, to = null, cidr = "0.0.0.0/0" }
  }
}

resource "aws_security_group" "this" {
  for_each = local.security_groups

  name_prefix = "${local.name}-${each.key}-"
  description = each.value
  vpc_id      = aws_vpc.main.id

  tags = { Name = "${local.name}-${each.key}" }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_vpc_security_group_ingress_rule" "this" {
  for_each = local.ingress_rules

  security_group_id            = aws_security_group.this[each.value.to].id
  description                  = each.key
  ip_protocol                  = "tcp"
  from_port                    = each.value.port
  to_port                      = each.value.port
  cidr_ipv4                    = each.value.cidr
  referenced_security_group_id = each.value.from == null ? null : aws_security_group.this[each.value.from].id
}

resource "aws_vpc_security_group_egress_rule" "this" {
  for_each = local.egress_rules

  security_group_id            = aws_security_group.this[each.value.from].id
  description                  = each.key
  ip_protocol                  = "tcp"
  from_port                    = each.value.port
  to_port                      = each.value.port
  cidr_ipv4                    = each.value.cidr
  referenced_security_group_id = each.value.to == null ? null : aws_security_group.this[each.value.to].id
}
