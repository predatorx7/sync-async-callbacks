# An Application Load Balancer in the public subnets. It terminates TLS and
# forwards plain HTTP to the API tasks in the private subnets.

resource "aws_lb" "api" {
  name               = "${local.name}-api"
  load_balancer_type = "application"
  internal           = false
  subnets            = aws_subnet.public[*].id
  security_groups    = [aws_security_group.this["alb"].id]

  # uvicorn keeps idle connections for 75 seconds (see the command in ecs.tf).
  # That must stay longer than this timeout, or the load balancer reuses a
  # connection that the task has just closed and answers 502.
  idle_timeout               = 60
  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "api" {
  name        = "${local.name}-api"
  vpc_id      = aws_vpc.main.id
  target_type = "ip"
  protocol    = "HTTP"
  port        = 8000

  # Requests are short, so a task that is leaving needs little time to finish
  # the ones it has.
  deregistration_delay = 30

  # /healthz, not /readyz. /healthz says that the process is up. /readyz also
  # checks Postgres and Redis, so a short database failover would fail it on
  # every task at once: the load balancer would have no healthy target and
  # ECS would replace all the tasks, which helps nothing. With /healthz the
  # tasks stay, answer 503 with Retry-After while the database is away, and
  # recover as soon as it's back.
  health_check {
    path                = "/healthz"
    matcher             = "200"
    interval            = 10
    timeout             = 5
    healthy_threshold   = 2
    unhealthy_threshold = 3
  }
}

resource "aws_lb_listener" "http" {
  load_balancer_arn = aws_lb.api.arn
  protocol          = "HTTP"
  port              = 80

  default_action {
    type = "redirect"

    redirect {
      protocol    = "HTTPS"
      port        = "443"
      status_code = "HTTP_301"
    }
  }
}

resource "aws_lb_listener" "https" {
  load_balancer_arn = aws_lb.api.arn
  protocol          = "HTTPS"
  port              = 443
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = aws_acm_certificate_validation.api.certificate_arn

  default_action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.api.arn
  }
}
