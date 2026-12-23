FROM python:3.12-slim

WORKDIR /opt/onvifproxy

COPY requirements.txt /opt/onvifproxy/requirements.txt
RUN pip install --no-cache-dir -r /opt/onvifproxy/requirements.txt

COPY app/ /opt/onvifproxy/app/

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 CMD ["python", "-m", "app.healthcheck"]

CMD ["python", "-m", "app.onvif_fov_proxy"]
