# Checks the plan against a mocked AWS provider, so `tofu test` needs no
# credentials and creates nothing.

mock_provider "aws" {
  override_data {
    target = data.aws_subnets.default
    values = { ids = ["subnet-00000000000000001"] }
  }
  override_data {
    target = data.aws_subnet.app
    values = { vpc_id = "vpc-00000000000000001" }
  }
}

variables {
  domain = "demo.example.com"
  ami_id = "ami-00000000000000001"
}

run "only_web_ports_are_open" {
  command = plan

  assert {
    condition     = toset([for rule in aws_vpc_security_group_ingress_rule.web : rule.from_port]) == toset([80, 443])
    error_message = "Inbound traffic must be limited to ports 80 and 443. Shell access goes through Session Manager."
  }
}

run "server_is_hardened" {
  command = plan

  assert {
    condition     = aws_instance.app.metadata_options[0].http_tokens == "required"
    error_message = "The instance metadata service must require IMDSv2 tokens."
  }

  assert {
    condition     = aws_instance.app.root_block_device[0].encrypted
    error_message = "The root volume must be encrypted."
  }
}

run "dns_names_follow_the_domain" {
  command = plan

  assert {
    condition     = toset([for record in aws_route53_record.host : record.name]) == toset(["api.demo.example.com", "grafana.demo.example.com"])
    error_message = "The API and Grafana must be served at api.<domain> and grafana.<domain>."
  }
}

run "a_domain_with_a_scheme_is_refused" {
  command = plan

  variables {
    domain = "https://demo.example.com"
  }

  expect_failures = [var.domain]
}

run "a_non_graviton_instance_type_is_refused" {
  command = plan

  variables {
    instance_type = "c7i.xlarge"
  }

  expect_failures = [var.instance_type]
}
