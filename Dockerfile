FROM mcr.microsoft.com/playwright/python:v1.63.0-noble
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir '.[mcp]' playwright==1.63.0
USER pwuser
WORKDIR /home/pwuser
ENTRYPOINT ["customshouse"]
CMD ["bench", "--no-baselines"]
