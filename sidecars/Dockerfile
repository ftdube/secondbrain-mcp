FROM alpine/git:v2.54.1@sha256:27279f417b0d0f6267fe22468fb12ecc2dd84783e6b44a6642d1c31f61e174b7

RUN adduser -D -u 1000 mcp

COPY push-sync.sh /
RUN chmod +x /push-sync.sh

ENTRYPOINT ["/push-sync.sh"]
