# The database migrations, packaged with dbmate. Every task runs this image
# in its "migrate" container before the application starts (see ecs.tf).
# It's the same dbmate version, with the same arguments, as the "migrate"
# service in compose.yaml, which mounts the migrations at the same path.
#
# Build it with service/db as the context. push-image.sh does that.
FROM ghcr.io/amacneil/dbmate:2.39.0
COPY migrations /db/migrations
