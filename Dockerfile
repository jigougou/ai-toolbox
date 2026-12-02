FROM python:3.10-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 toolbox \
    && useradd --uid 10001 --gid toolbox --no-create-home toolbox \
    && mkdir /app/data && chown toolbox:toolbox /app/data
COPY --chown=toolbox:toolbox toolbox ./toolbox
COPY --chown=toolbox:toolbox tools ./tools
USER toolbox
EXPOSE 8000
CMD ["uvicorn", "toolbox.app:app_from_env", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-proxy-headers"]
