FROM python:3.12-slim-trixie
RUN mkdir -p /data /app && chown 10001:10001 /data && chmod 700 /data && openssl version
WORKDIR /app
COPY dashboard/board.py dashboard/marks.py dashboard/history.py dashboard/server.py dashboard/serve.py dashboard/remote_gpu.py dashboard/validation.py dashboard/view.html /app/
ARG BOARD_VERSION=dev
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOARD_VERSION=${BOARD_VERSION}
USER 10001:10001
EXPOSE 8787
VOLUME /data
ENTRYPOINT ["python","/app/serve.py"]
