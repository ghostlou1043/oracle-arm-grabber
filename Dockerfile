# Oracle Cloud 抢机脚本镜像
# 基于 Debian 的 slim 镜像，自带 curl / wget 等工具，方便测试容器出口 IP：
#   docker exec -it oracle-grabber curl ifconfig.me
#   docker exec -it oracle-grabber wget -qO- ifconfig.me
FROM python:3.12-slim

# 安装网络诊断工具（curl/wget/ca-certificates/iputils-ping/dnsutils）与 tzdata
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl \
        wget \
        ca-certificates \
        iputils-ping \
        dnsutils \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先装依赖（利于层缓存）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 再拷贝脚本模块
COPY oci_common.py resizer.py grabber.py ./

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

ENTRYPOINT ["python", "-u", "grabber.py"]
