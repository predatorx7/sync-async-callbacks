# A public hosted zone for the domain. It answers only after you delegate the
# domain to it: add the name_servers output as NS records at your DNS provider.
resource "aws_route53_zone" "main" {
  name = var.domain
}

resource "aws_route53_record" "host" {
  for_each = toset(["api", "grafana"])

  zone_id = aws_route53_zone.main.zone_id
  name    = "${each.key}.${var.domain}"
  type    = "A"
  ttl     = 300
  records = [aws_eip.app.public_ip]
}
