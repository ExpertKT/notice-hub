# 群务台单镜像：`python main.py run` 常驻，网页服务在 8766。
# 数据不写在镜像里：/app/data 与 /app/logs 各挂一个卷（见 docker-compose.yml）。
FROM python:3.12-slim

# tzdata 是为了让容器里的「今天」跟本地一致：行程、课表、截止时间都按本地日期算。
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai \
    NOTICEHUB_WEB_HOST=0.0.0.0 \
    NOTICEHUB_WEB_PORT=8766 \
    NOTICEHUB_DATA_DIR=/app/data \
    NOTICEHUB_LOG_DIR=/app/logs

WORKDIR /app

# 依赖单独一层：只改代码时不必重装。
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8766

# 容器里是 Linux，程序默认只听 127.0.0.1（noticehub/config.py:32-33），
# 所以上面的 NOTICEHUB_WEB_HOST=0.0.0.0 不能省，否则端口映射进来也连不上。
# 监听在环回以外时程序会自己生成访问令牌并存进数据库（noticehub/webapp.py:5156-5163），
# 令牌打在启动日志里；想固定一个就用 NOTICEHUB_WEB_TOKEN。
# /api/health 免鉴权，库读不了时返回 503（noticehub/routes.py:28），健康检查就靠这个状态码。
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8766/api/health', timeout=4)"

CMD ["python", "main.py", "run"]
