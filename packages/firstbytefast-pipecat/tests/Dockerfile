# Verification image: real pipecat-ai + the two local packages.
#   docker build -f packages/firstbytefast-pipecat/tests/Dockerfile -t cc-tq-pipecat-test .
#   docker run --rm cc-tq-pipecat-test
FROM python:3.12-slim
RUN pip install --no-cache-dir "pipecat-ai>=1.5,<2" aioquic "firstbytefast-agents[quic]>=0.3.0"
WORKDIR /w
COPY packages/firstbytefast-pipecat /w/firstbytefast-pipecat
ENV PYTHONPATH=/w/firstbytefast-pipecat
CMD ["python", "/w/firstbytefast-pipecat/tests/smoke.py"]
