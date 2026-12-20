FROM python:3.12-slim

WORKDIR /opt/onvifproxy

COPY requirements.txt /opt/onvifproxy/requirements.txt
RUN pip install --no-cache-dir -r /opt/onvifproxy/requirements.txt

COPY app/ /opt/onvifproxy/app/

CMD ["python", "-m", "app.onvif_fov_proxy"]
