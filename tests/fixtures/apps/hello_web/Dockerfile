FROM python:3.12-slim
WORKDIR /app
COPY app.py .
RUN useradd --create-home app
USER app
EXPOSE 8000
CMD ["python", "app.py"]
