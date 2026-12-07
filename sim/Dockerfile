# HashKV 本地回包样例：纯标准库 Python 服务，无第三方依赖。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv/sim

# 只拷贝样例服务（sim 包为自包含单文件 + __init__）
COPY sim ./sim

EXPOSE 2379

HEALTHCHECK --interval=10s --timeout=5s --start-period=3s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:2379/sim/health', timeout=3); sys.exit(0 if r.status == 200 else 1)"

CMD ["python", "-m", "sim.hashkv_sim", "--host", "0.0.0.0", "--port", "2379"]
