FROM python:3.11-slim

RUN pip install requests

COPY zte-hack.py .

EXPOSE 8081/tcp
CMD ["python3", "zte-hack.py"]
