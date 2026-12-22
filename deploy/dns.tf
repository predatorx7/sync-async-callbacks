# A public hosted zone for the domain. It answers only after you delegate the
# domain to it: add the name_servers output as NS records at your DNS provider.
resource "aws_route53_zone" "main" {
  name = var.domain
}

# The certificate of the load balancer. ACM issues it after it finds the
# validation record below in public DNS, so the first apply waits here until
# the domain is delegated. See "Deploy" in README.md for the order.
resource "aws_acm_certificate" "api" {
  domain_name       = local.api_host
  validation_method = "DNS"

  lifecycle {
    create_before_destroy = true
  }
}

locals {
  # A certificate for one name has one validation record.
  certificate_validation = one(aws_acm_certificate.api.domain_validation_options)
}

resource "aws_route53_record" "certificate_validation" {
  zone_id         = aws_route53_zone.main.zone_id
  name            = local.certificate_validation.resource_record_name
  type            = local.certificate_validation.resource_record_type
  ttl             = 60
  records         = [local.certificate_validation.resource_record_value]
  allow_overwrite = true
}

resource "aws_acm_certificate_validation" "api" {
  certificate_arn         = aws_acm_certificate.api.arn
  validation_record_fqdns = [aws_route53_record.certificate_validation.fqdn]
}

resource "aws_route53_record" "api" {
  zone_id = aws_route53_zone.main.zone_id
  name    = local.api_host
  type    = "A"

  alias {
    name                   = aws_lb.api.dns_name
    zone_id                = aws_lb.api.zone_id
    evaluate_target_health = true
  }
}
