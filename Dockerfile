FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HOME=/opt/hf PIP_NO_CACHE_DIR=1
WORKDIR /app

RUN pip install torch==2.16.0 --index-url https://download.pytorch.org/whl/cpu
COPY requirements.txt .
RUN pip install -r requirements.txt

ARG MODEL=sentence-transformers/all-mpnet-base-v2
ARG MODEL_REVISION=e8c3b32edf5434bc2275fc9bab85f82640a19130
RUN python -c "from sentence_transformers import SentenceTransformer as S; S('${MODEL}', revision='${MODEL_REVISION}').save('/opt/model')" \
    && chmod -R a+rX /opt/model && rm -rf /opt/hf
ENV HF_HUB_OFFLINE=1 MODEL_NAME=/opt/model

COPY mailtriage mailtriage
COPY documents documents
COPY data data

RUN useradd --system --uid 10001 app && mkdir /data && chown app /data
USER app
ENV DB_PATH=/data/mailtriage.db
EXPOSE 8000
CMD ["uvicorn", "--factory", "mailtriage.web:create_app", "--host", "0.0.0.0", "--port", "8000"]
