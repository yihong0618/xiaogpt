FROM python:3.14

WORKDIR /app
COPY . .

RUN pip install "pdm[locked]==2.29.2" && \
    pdm install --prod --no-self --frozen-lockfile

ENV XIAOGPT_MI_TOKEN_PATH=/config/.mi.token
ENV XDG_CONFIG_HOME=/config
ENV XIAOGPT_PORT=9527
# Web 管理中心在容器内默认监听所有网卡；必须通过 XIAOGPT_WEB_PASSWORD 或
# 挂载卷中的 config.yaml（web.password_hash）配置管理员密码后才会启动。
ENV XIAOGPT_WEB_HOST=0.0.0.0
VOLUME /config
EXPOSE 9527 9528
ENTRYPOINT ["pdm", "run", "xiaogpt.py"]
