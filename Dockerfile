FROM python:3.11-slim

# Ties the image to the repository on GitHub's container registry.
LABEL org.opencontainers.image.source="https://github.com/sashabatin/yonchee_app"

WORKDIR /app

# One system package: the Azure Speech library loads the ALSA sound library
# when it starts, even though the bot only writes audio to a file.
# ffmpeg is gone (it was most of the image): Azure Speech returns Ogg/Opus, the
# format of Telegram voice messages. Pages that Azure Read cannot read go to
# Claude, and PDFs are turned into images in-process by PyMuPDF.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libasound2 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["python", "app.py"]
