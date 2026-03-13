FROM python:3.13-slim

WORKDIR /app

# Install uv
RUN pip install uv

# Copy project files
COPY pyproject.toml uv.lock ./

# Install dependencies via uv
RUN uv pip install --system .

# Copy source
COPY . .

EXPOSE 3011

CMD ["python", "rocketchat.py"]