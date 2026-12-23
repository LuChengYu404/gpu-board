FROM docker.io/library/buildpack-deps:bookworm-scm@sha256:f72a59dae9cb6862c944362ab93ec2d99cda8d2b8dbbabfb4b0b8a2ae832ebae
WORKDIR /app
COPY collector.py /app/collector.py
ARG BOARD_VERSION=dev
ENV BOARD_VERSION=${BOARD_VERSION}
LABEL org.opencontainers.image.version=${BOARD_VERSION}
HEALTHCHECK --interval=15s --timeout=4s --start-period=20s --retries=2 CMD ["python3","-IB","/app/collector.py","--healthcheck"]
ENTRYPOINT ["python3","-IBu","/app/collector.py"]
