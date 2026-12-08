FROM python:3.11-slim
WORKDIR /opt/audiobook
COPY coordinator /opt/audiobook/coordinator
# #126: shared package-contract module (admission gate imports it).
COPY package_contract /opt/audiobook/package_contract
COPY config/coordinator.yaml /opt/audiobook/config/coordinator.yaml
# #146: jobs.py loads /opt/audiobook/schemas/job.json at import time.
COPY schemas /opt/audiobook/schemas
RUN pip install --no-cache-dir -r /opt/audiobook/coordinator/requirements.txt
ENV PYTHONPATH=/opt/audiobook
ENV COORDINATOR_CONFIG=/opt/audiobook/config/coordinator.yaml
EXPOSE 8000
CMD ["python", "-m", "coordinator.main"]
