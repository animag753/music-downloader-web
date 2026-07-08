FROM mcr.microsoft.com/playwright/python:v1.38.0-jammy

WORKDIR /app

# Upgrade pip
RUN pip install --no-cache-dir --upgrade pip

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Ensure playwright browsers are installed just in case
RUN playwright install chromium

COPY . .

EXPOSE 5000

# Run Flask on all interfaces so it's accessible outside the container
CMD ["flask", "run", "--host=0.0.0.0"]
