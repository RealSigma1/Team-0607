FROM python:3.13-slim AS dependencies

COPY requirements.txt .
RUN python -m venv --without-pip /opt/drivepoint \
    && python -m pip --python /opt/drivepoint install --no-cache-dir -r requirements.txt \
    && python -m pip --python /opt/drivepoint check

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENV PATH="/opt/drivepoint/bin:${PATH}"
WORKDIR /app

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update -o APT::Update::Error-Mode=any \
    && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
    && /usr/local/bin/python -m pip uninstall -y pip \
    && groupadd --system drivepoint && useradd --system --gid drivepoint drivepoint

COPY --from=dependencies /opt/drivepoint /opt/drivepoint
COPY manage.py .
COPY config/ config/
COPY fleet/ fleet/

USER drivepoint
EXPOSE 8000
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000", "--noreload"]
