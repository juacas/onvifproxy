FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY onvif_fov_proxy.py /app/onvif_fov_proxy.py
COPY dahua_camera.py /app/dahua_camera.py
COPY dahua_mqtt.py /app/dahua_mqtt.py
COPY fov_math.py /app/fov_math.py
COPY onvif_security.py /app/onvif_security.py
COPY calibration.html /app/calibration.html

CMD ["python", "/app/onvif_fov_proxy.py"]
