ARG BASE_IMAGE=chatgpt2api-chatgpt2api
FROM ${BASE_IMAGE}

# 实验依赖仅安装到派生镜像，不改变生产容器或项目依赖锁。
RUN uv pip install --python /app/.venv/bin/python aiortc==1.15.0
COPY . /lab
ENV PYTHONPATH=/lab PYTHONUNBUFFERED=1
WORKDIR /lab
CMD ["/app/.venv/bin/python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
